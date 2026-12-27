# OpenSandbox operator broker for a development fixture

The broker accepts worker protocol v2 on a Linux Unix socket for development
verification. It authorizes one worker UID and one fixture repository, Issue number, source SHA
and image digest. It exposes one operation, an implementation of that fixture.
OpenSandbox owns container operations. The broker does not require a Docker
client, daemon endpoint, or host shell proxy.

## Provision the dedicated service and image

- Use the OpenSandbox **release-1.3.1 Docker backend** and digest-pin its Execd
  image from the same release. The broker uses the authenticated lifecycle API
  on a numeric IPv4 loopback port. Configure Docker bridge networking, a
  dedicated port allocation range, `publish_host = "127.0.0.1"`, and endpoint
  discovery that returns `127.0.0.1`, `localhost`, or an explicitly pinned
  IPv4 advertisement. For example, if discovery returns `172.27.0.1:43264`,
  pin `172.27.0.1` and the dedicated range while keeping the actual Docker
  publish address at `127.0.0.1`.
  Use a separate service with a required lifecycle API key, no sandbox binds,
  no host network or PID namespace, no privileged runtime, no shared volumes,
  no auth-bearing workload environment, and no auto-renewal. This route uses
  no OpenSandbox configured egress sidecar or credential proxy. The operator
  must enforce idle sibling expiry and restrict the dedicated bridge's job
  egress at the host, including access to host services, the control plane
  and private networks. The sibling needs only the inbound broker data-plane
  connections for the canary. Use the Docker configuration supported by the
  pinned release. [OpenSandbox 1.3.1 configuration](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/server/configuration.md)
- Require init authentication in the dedicated lifecycle server configuration.
  On the pinned Docker backend the operator sets it through the sandbox
  environment table. The broker's create request sends only the per-job
  `EXECD_ACCESS_TOKEN` verifier in its environment field.

  ```toml
  [docker.sandbox_env]
  EXECD_INIT_AUTH = "true"
  ```

- Supply a reviewed Linux workload image by digest. It needs trusted
  root-owned `/bin/sleep`, `/bin/bash`, `/usr/bin/env`, `/usr/bin/git`,
  `/usr/bin/python3` with Linux pidfd support, `/usr/bin/setpriv`, and native
  Codex 0.179.0 at `/usr/local/bin/codex`. Include the fixture's test tools
  in the image, with no external dependency download during the test.
  Reserve UID and GID 1000 for workload code and provide a canonical
  `/home/node` writable by that UID. The broker creates a fresh private
  executor home and an empty `CODEX_HOME` beneath it. Checkout and test
  temporary directories stay in the sibling's private `/tmp`. Codex 0.179.0
  requires its helper aliases to live outside the system temporary directory.
  [Codex helper home validation](https://raw.githubusercontent.com/openai/codex/rust-v0.179.0/codex-rs/arg0/src/lib.rs#L338-L357)
- Execd and the inert image
  entrypoint run as the container's control UID. The pinned image and server
  must support fixed Execd commands under UID/GID 1000 and a fixed control
  command under UID/GID 0 in the container PID namespace. The latter stops
  UID 1000 writers using pidfds and drops to UID/GID 1000 before accessing
  any model-writable path. The job initialization, source checkout, exec-server,
  model commands and tests all run under UID/GID 1000 with new privileges
  disabled. No job-selected command runs under the control UID.
- Run the broker under a distinct non-root service account. Provision an
  owner-only persistent state directory, a worker-traversable runtime
  directory owned by the broker without group or world write permissions,
  and a group shared by broker and worker for the socket. The worker must
  run under the UID as seen by the broker's Linux kernel, including any
  container UID mapping. The service account needs only that group and its
  own state, lifecycle key and Codex home. Use service-manager cgroup cleanup
  for the app-server process and its children, for example systemd
  `KillMode=control-group`. Give graceful shutdown at least 30 seconds.
  Have the service manager remove the runtime socket directory between
  instances. Preserve the private broker state directory through restarts.
- Put the lifecycle API key in a regular restricted file owned by root or the
  broker. Use the broker's private authenticated Codex home, with no enabled
  MCP servers, external tool connectors, project trust, hooks, plugins or
  custom executors. Use the official native Codex 0.179.0 controller binary.
  Its clean working directory and minimal process environment are separate
  from the job. The broker disables apps, plugins, hooks and the default
  local executor. Model authentication stays with this controller.

The broker discovers port 44772 and port 8080 by separate authenticated
lifecycle calls. It validates the advertised host, the allocated port range
and the exact path for each service. Both connections use the allocated port
on numeric loopback. Execd receives a different job-scoped bearer, whose
one-way verifier is supplied at allocation. The broker retries the authenticated
probe of an absent command for up to 15 seconds. It requires the authenticated
404 and a 401 without the job bearer before any command or transfer. Execd
commands consume the pinned release's newline-delimited JSON events and
require an explicit zero exit code for foreground commands. Execd carries
fixed setup, pinned source transfer, test and collection operations. Source transfer
uses the UID/GID-scoped endpoint with the named JSON file `metadata.json`
as the first multipart part, followed by `source.pack`. The broker
keeps API credentials and model credentials outside the exec-server. Its loopback relay
connects only to the discovered host allocation for container port 8080.
The exec-server listens on the sibling interface for Docker's port mapping.
It receives only the SHA-256 verifier of a fresh job bearer. The broker
retries connection failures and early protocol closes within a 10-second
startup window. It requires an explicit 401 or 403 before starting the
app-server, which then authenticates to the job exec-server with the bearer.
The thread and turn both select that single remote environment. If the
startup probe fails, one authenticated Execd status read reports whether the
launcher is still running or exited, and includes a verified numeric exit
code when available. The broker omits command lines, tool output, and secrets
from this diagnosis.
[OpenSandbox Docker endpoint mapping](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/server/opensandbox_server/services/docker/networking.py)
[Codex exec-server 0.179.0](https://raw.githubusercontent.com/openai/codex/rust-v0.179.0/codex-rs/exec-server/README.md)

The broker journals an idempotent lease before allocation and tags the
sandbox with a discovery ID. It closes the relay and stops app-server
before collection. Collection stops remaining workload processes before
reading paths, modes and digests without executing job-local Git hooks or
config. The broker fetches only changed regular files and verifies their
size and digest against that metadata. Its acceptance authority is the
completed Codex turn, the verified sparse delta and the configured test
result. Model prose is not used as an acceptance signal.

The acceptance driver runs the pinned repository's `bash scripts/test.sh <case>`
with the operator-selected relative regular file. It requires exit 0
after editing and refuses changes to the selected test file or test runner.
The test process must leave the captured result unchanged. Untracked output
in the usual disposable directories is excluded, while every tracked path in
those directories is still inspected. The image must already provide the
runtime and dependencies needed by that test, including any build tools.
Repositories without this test entry point or a suitable independent case are
outside this route. `--require-failing-baseline` is for deterministic canaries.
It additionally requires a pre-edit exit 1 and a clean post-baseline scan.
The worker still validates the sparse delta independently before publication.

Cleanup uses authenticated Docker-backend DELETE plus independent GET.
A successful handoff requires the synchronous deletion acknowledgment from
the pinned Docker 1.3.1 implementation and subsequent absence. A bare 404, a
lost DELETE acknowledgment, or a failed readback never authorizes a result.
This confirmation depends on the pinned Docker backend executing container
removal before returning. The generic lifecycle response does not attest
termination for other backends. On lost create, worker disconnect, or restart,
the broker reconciles the retained lease instead of submitting again. If
control connectivity stays down, the server's non-renewed TTL is the
independent stop path, and the journal keeps admission closed while recovery
is uncertain. Reusing the state path under another fixture or lifecycle
endpoint is refused. [Docker deletion implementation](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/server/opensandbox_server/services/docker/docker_service.py#L1147-L1204)
[Lifecycle deletion contract](https://raw.githubusercontent.com/opensandbox-group/OpenSandbox/release-1.3.1/specs/sandbox-lifecycle.yml#L1060-L1076)

## Start the candidate and verify the unpublished handoff

After reviewing the source, start the broker as its service account under the
dedicated service manager. From the root operator shell, substitute the broker
user, group, checkout virtual-environment Python, and fixture values below.
The key file argument contains a path only.

```sh
systemd-run --unit=ac-3499-broker --uid="$BROKER_USER" \
  --property="SupplementaryGroups=$WORKER_SOCKET_GROUP" \
  --property=RuntimeDirectory=ac-3499 --property=RuntimeDirectoryMode=0755 \
  --property=StateDirectory=ac-3499 --property=StateDirectoryMode=0700 \
  --property=KillMode=control-group --property=TimeoutStopSec=35s \
  "$CHECKOUT_VENV_PYTHON" -m auto_coder.opensandbox_broker \
  --socket /run/ac-3499/broker.sock --socket-gid "$WORKER_SOCKET_GID" \
  --worker-uid "$WORKER_UID" --state-dir /var/lib/ac-3499 \
  --opensandbox-origin http://127.0.0.1:8090 \
  --api-key-file "$LIFECYCLE_KEY_FILE" \
  --port-min 40000 --port-max 60000 \
  --advertised-endpoint-host "${EXECD_ADVERTISED_HOST:-localhost}" \
  --image "$FIXTURE_IMAGE_DIGEST" --repository "$FIXTURE_REPOSITORY" \
  --issue "$FIXTURE_ISSUE" --revision "$FIXTURE_SHA" \
  --codex "$NATIVE_CODEX_BIN" --codex-home "$BROKER_CODEX_HOME" \
  --model gpt-6.2-sol --test-case tests/test_fixture.py --require-failing-baseline --job-seconds 180
```

Use the four worker variables in the
[development Issue feature](opensandbox-issue-implementation.md) and its
target-scoped runner procedure. Do not run the daemon or invoke the explicit
CLI finalization path for the canary. Check the broker's logged verified
revision, UID 1000, pre/post test exits, and sandbox ID with authenticated
deletion and absence. Independently check the final job manifest against the
admitted SHA and expected one-file edit. Confirm the fixture reference and
PR set remain unchanged. Use separately authorized synthetic fixture Issues
for missing endpoint, invalid result, and disconnect/lease cleanup checks.

Run the offline protocol regressions from the existing project environment.

```sh
bash scripts/test.sh --ci-tests-only tests/test_opensandbox_broker.py tests/test_opensandbox_issue.py
```

## Recorded Outliner-tree development canary

On December 27, 2026, the scaled protocol v2 candidate completed an
unpublished canary on a synthetic Issue and adopted specification built from
Outliner snapshot `c18a1de06a771ff597cec9aa6319e4fdd1209fb2`. The base
archive was 28,078,080 bytes. The synthetic checkout contained 3,473 tracked
files at admitted revision `59fde07d3274630efd779e6b72c89809290e9b44`.

Ordinary Issue admission ran in a network-disabled UID 65534 development
worker with a separate authenticated UID 1000 broker. Codex 0.179.0 ran a real
GPT-6.2 Sol turn using the UID 1000 sibling for commands. The independent
fixture test exited 1 before the edit and 0 afterward. The ordinary handoff
manifest contained only `fixture_calc.sh`. The operator verified authenticated
deletion and absence of the sibling. The run stopped at the unpublished
handoff, with finalization disabled and no new remote refs or PRs. The operator
also recorded 168 passing relevant regression tests. The evidence covers
the unpublished synthetic fixture in the isolated development environment.
