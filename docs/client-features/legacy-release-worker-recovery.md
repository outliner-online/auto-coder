# Offline legacy Release recovery preparation

The separate local operation `python -m auto_coder.legacy_release_recovery`
prepares evidence for the historical Release bootstrap worker that predates the
typed startup-access outcome. Its default behavior is **prepared but not activated**. An explicit, separate
[maintenance authorization](release-maintenance-startup.md) can retire only local
ownership and activate a bounded guidance worker while global work stays suspended.
It adds no MCP/HTTP operation or START override and changes neither
`RECONCILE_STARTUP_FAILURE` nor `RECOVER_PREVIOUS`. A local operator with the same
UID and access to the private runtime/workspace directories is the authentication
boundary; it grants no privileges. No root, sudo, credentials, network service,
or generated verifier change is needed.

Run only offline in the same Linux PID namespace and filesystem context as the
configured worker, with the Supervisor stopped. Supply the normal immutable
Supervisor environment (instance, repository, channel, runtime/workspace roots
and bootstrap interpreter), then the local command's required flags:

```sh
python -m auto_coder.legacy_release_recovery \
  --operation-id <stable-operator-operation-id> \
  --expected-instance <configured-release-instance> \
  --expected-sha256 <sha256-of-entire-state.json-bytes> \
  --pid <old-integer-pid> --start-token <old-linux-start-token> \
  --generation <old-deployment-generation>
```

This is a future controlled integration procedure, not authorization to read a
live journal or run it automatically during deployment. The repository is fixed
to `outliner-online/auto-coder`, channel to `release`; instance, exact journal byte
digest, PID, token and generation are mandatory comparisons. Historical journals
lack repository/instance attribution: the scope comes from trusted local operator
configuration and is explicitly labeled as such, never retrospective worker proof.
The old token is corroborated against all retained lifecycle snapshots. Neither
operator-supplied booleans nor an assertion about the GitHub 403 is accepted as
proof of dispatch exclusion.

The closed compatibility profile is schema 1 with exactly `operations`, `worker`,
`stopped=false`, `stop_verified=false`, `selected_runtime_id=bootstrap`, and
`launch_intent=null`. The worker requires integer PID, decimal Linux token, null
`process_run_id`, a 32-character lowercase hexadecimal deployment generation,
bootstrap runtime, null READY and READY path, numeric start time, and
`launch_operation_id=bootstrap-initial-start`. Only optional UNAVAILABLE binding
status and true stop-request flag with optional numeric stop-request time are
accepted. Absent worker fields, unknown fields, verified serving bindings, typed
startup bindings and duplicate JSON keys are rejected, not migrated.

Exactly two operations are supported: `bootstrap-initial-start` START with a
RUNNING worker spawn receipt and `container-shutdown-<32 lowercase hex>` ordinary
stop with UNKNOWN for that same complete lifecycle. Each has exactly request,
runtime and result, optionally a matching request digest and/or valid effect
generation. The bootstrap runtime has exactly runtime ID, absolute interpreter
path and null READY; stop runtime is null. Snapshots can differ only in the
explicitly permitted unavailable-binding and stop-request observations. Earlier
missing digests/effects remain absent in the retained bytes; they are not inferred.
Additional or unrelated launch, stop, restart, deployment, preparation or inflight
records are refused. Other historical shapes require an explicit separately
reviewed compatibility contract; this operation does not guess their meaning.

The probe holds the existing Supervisor `owner.lock` using the same OS lock as
normal lifecycle ownership. It rejects a live or reused old PID, unreadable
identity, visible same-UID worker/Supervisor candidates, reachable management or
control sockets, and untrusted file ownership/modes or symlinks. An existing
worker Git lock must have exactly the old local PID, local hostname and ISO start
time; its byte digest is retained. It is PID-only evidence, not a lifetime lock.
Absent or stable owned refused-connection socket entries are observed without
removal. These are point-in-time local observations, not a global proof about
other PID namespaces, external services, detached work, or graceful shutdown.

An atomically published, fsynced `supervisor/legacy-prepared-<operation-id>/`
contains `journal.bin` (the entire original bytes) and `manifest.json`. Files are
owner-only. The live journal is never rewritten, truncated, reset, or removed.
Retrying the same operation with the same fences and unchanged journal reads the
same evidence, even after a lost response; changed fences or retained bytes
conflict. Partial unpublished directories have no authority. No process is
launched, signaled, replayed or automatically recovered. UNKNOWN stays UNKNOWN;
`stop_verified` remains false and `dispatch_state` remains unknown.

Activation is blocked because `WorkerSupervisor._receipt` relies on a genuine
worker terminal receipt's `unsettled_count`, and `worker_management_bridge.py`
obtains unsettled identities from the live engine gate. In
`invocation_admission.py`, `InvocationAdmissionGate.__init__` initializes new
in-memory `_all` and `_active` collections; `AutomationEngine.__init__` constructs
that new gate. Its documented qualifying scope excludes ordinary GitHub and
maintenance operations. Consequently even an empty new gate cannot establish
that all historical external effects are absent. Neither provides an
authoritative offline enumeration of legacy external effects and durable work
or a quarantine checked before fresh work admission. `lock_manager.py` uses a
PID-only Git file, including an existence-check/write acquisition; it cannot hold
exclusion through a future launch. Inventing zero pending work from a missing
receipt or counters would be unsafe. The manifest records unresolved effects and
durable work as not replayed/not admitted, retaining the entire journal; it does
not claim to enumerate or quarantine external systems individually. The existing
UNKNOWN stop and old worker continue fencing START. This global admission hold
is the prepared lane's quarantine boundary.

A later reviewed activation needs authoritative legacy work/effect ownership and
an enforced quarantine/admission contract plus machine-held exclusion through
normal staged-runtime launch. It must preserve the old receipts, resolve only
explicitly owned local obligations, leave unrelated UNKNOWN operations blocking,
and use the ordinary verified new-generation START. Default preparation provides no activation. The separate maintenance operation
supplies a bounded activation without normal dispatch or bootstrap fallback.

Run `bash scripts/test.sh --ci-tests-only tests/test_legacy_release_recovery.py`
for synthetic local CLI, real clean process, lock/socket, exact-shape, retry and
production lifecycle rejection checks. Existing startup proof/access and
Supervisor tests remain the contract for normal new-generation launches. These
tests do not certify the actual historical volume, a production container/PID
namespace, or successful post-recovery work admission.
