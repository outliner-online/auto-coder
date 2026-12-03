# Explicit Release maintenance after legacy predecessor retirement

A local operator can retire an exactly corroborated dead legacy bootstrap
lifetime and explicitly start a **Release maintenance worker** in an independently
verified staged runtime. This is a local ownership transition, not proof of
pre-dispatch failure or successful graceful stop. It never changes old UNKNOWN
results or replays their effects. It does not resume normal automation.

The startup audit is why the normal daemon is unsuitable for this operation.
`AutomationEngine.start_automation` recovers issue routing and invalidation stores,
enqueues invalidations, starts pending-work recovery (including Codex retry
handoffs), the merge-operation scheduler and Claude follow-up recovery before
startup reconciliation finishes. Local finalizers and completion callbacks can
publish or schedule work. The post-reconciliation worker barrier does not prohibit
all those mutations. Maintenance therefore uses a separate fixed module,
`auto_coder.release_maintenance_worker`, with no `AutomationEngine` construction,
startup recovery, pending retries, merge handlers, local finalizers, producer,
workers, webhooks, optional secret sync, or automatic updater. The ordinary CLI
and `start_automation` also reject a persisted maintenance suspension before their
initialization/recovery tasks; `--force` cannot open this gate.

## Local authorization and activation

Use the same private canonical runtime, workspace, instance, channel and repository
configuration as the Supervisor, in its Linux PID namespace, with the old Supervisor
stopped. Local same-UID access to the private runtime volume authenticates the
operator; no caller boolean, credential change, privilege escalation, arbitrary
command, CWD or socket path is accepted. The separate preflight runtime is not the
canonical runtime. Machine process scanning rejects matching or unidentifiable
worker candidates, while a positively identified different absolute runtime is
outside this canonical owner's scope. Environment values are never emitted or
retained by that probe.

The [legacy preparation contract](legacy-release-worker-recovery.md) retains the
entire original state bytes first. Activation requires the narrower independently
observed profile: both legacy operations have valid original digest,
effect-generation, runtime, request and result fields. A missing modern typed
startup binding is accepted only in that closed legacy profile. No binding or
startup outcome is synthesized. Extra fields/actions, unrelated inflight work,
changed lifetime snapshots, live/reused or unreadable old PID identity, competing
canonical workers, held exclusion, or conflicting endpoints fail closed.

Keep the existing guidance opt-in explicitly enabled:
`AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION=1`. Supply the preparation command
with `--maintenance-authorization '<JSON>' --runtime-id <staged-runtime-id>` in
addition to its exact original instance, PID, token, generation and byte-digest
fences. The JSON has exactly these fields:

```json
{
  "version": 1,
  "authorization_id": "<32 lowercase hexadecimal characters>",
  "operation_id": "<exact 64-hex native management correction operation ID>",
  "issue_number": 123,
  "expected_body_sha256": "<exact UTF-8 Issue body SHA-256>",
  "findings_sha256": "<exact UTF-8 authorized findings SHA-256>",
  "expires_at": 1800000000
}
```

Values are operator data, not library constants. Authorization must be current
and last at most one hour when accepted. Use the native management operation ID
for the authenticated principal/client/target and chosen idempotency key (an
authenticated request against an unavailable worker returns its operation ID
without enqueueing or publishing): the
existing `_issue_guidance_owner` prefix plus the idempotency-key digest. This binds
the job to its existing authenticated management owner; do not invent a new remote
authentication route or relax target policy. The root operator must obtain these
exact values through the authorized management context before local activation.

Authorization holds both canonical `supervisor/owner.lock` and
`supervisor/worker-transition.lock`. The normal Supervisor holds both throughout
its lifetime too. Under that exclusion the operation rechecks the original bytes,
legacy compatibility, process/lock/socket observations and native staged READY
verification, then atomically records `legacy_maintenance` in the existing state.
The original operation records and retired worker/runtime remain present, and the
byte-exact journal remains in its immutable-by-operation preparation bundle.
`worker=null` retires local ownership only: `stopped` and `stop_verified` remain
false. `automation_suspended=true` is sticky. A repeated identical authorization
is readback; changed scope conflicts. Failed or ambiguous persistence never
triggers a launch.

Start the normal fixed Supervisor service against that state. Boot and warm
reconstruction do not launch maintenance automatically. Inspect through the local
supported CLI, which only connects to the configured canonical control socket and
checks its owner, peer and lifetime:

```sh
python -m auto_coder.release_maintenance inspect --operation-id inspect-maintenance
python -m auto_coder.release_maintenance start --operation-id maintenance-start \
  --expected-incarnation <current-supervisor-incarnation> \
  --expected-runtime-id <current-selected-runtime-id>
```

For initial retirement there is no current worker, so omit the generation and run
ID fences to supply null. A start uses the exact runtime pinned at authorization,
revalidates its original READY at the launch boundary, and executes that
interpreter with `-I -m auto_coder.release_maintenance_worker` in the immutable
configured workspace. Bootstrap fallback and command/path injection are absent.
The child corroborates its parent or published lifetime, installed runtime marker,
repository ownership and accepted authorization before binding the canonical
worker socket. Native source/version/lock/content verification and nonce-bound
PID/lifetime observations retain their existing authority and verifier scope.

A durable pre-spawn intent blocks a second launch after an ambiguous failure.
Same-ID retry reads the original result. Ordinary START, STOP, RESTART, deployment
and recovery paths do not exempt the old UNKNOWN operation. Other lifecycle
records introduced after authorization prevent maintenance start as well. No
ordinary PR/Issue work is admitted just because local ownership was retired.

## Scoped guidance and truthful status

`MAINTENANCE_STARTED` is a local process receipt. `MAINTENANCE_READY` requires a
live observed bridge and enabled live guidance service. The observation reports
`lifecycle.state=maintenance_ready`, `startup_reconciled=false`,
`daemon_serving=false`, `invocations.state=suspended`, and
`legacy_work=unresolved_suspended`. It includes the exact job authorization and
`all_automation_suspended=true`; it does not invent zero unsettled legacy work.
Expiry removes guidance readiness. Unavailable observations do not retain READY.

The existing authenticated private guidance MCP request/poll/publish tools can use
this state only for the pinned operation, Issue, body version and findings. Their
ordinary principal/client/target/grant checks remain in place. Management accepts
maintenance readiness solely for guidance; reevaluation and other automation
still require ordinary daemon readiness. The worker registers observation/native
consumer identity and guidance routes only. Global API, reevaluation and automation
routes are absent. Guidance storage is isolated under the authorization-specific
Supervisor directory, so old global guidance queues are never polled.

The existing body/updated-at checks, requirement-preserving generation, separate
candidate-digest publish command, short publish deadline, fresh readback and
no-retry ambiguous PATCH behavior remain unchanged. A proposal is not publication.
UNKNOWN publication stays UNKNOWN across worker restart. A second job, different
Issue/version/findings, stale worker fences or unscoped read is refused. Credential
selection is lazy through the ordinary `create_controller_client` and permissions
are checked by the existing issue adapter when that exact job runs; maintenance
readiness is not proof that GitHub/provider credentials will succeed.

## Stop, restart, and leaving maintenance

During closure the Supervisor reports `MAINTENANCE_DRAINING`.
Use `python -m auto_coder.release_maintenance stop` with a new operation ID, current
Supervisor incarnation, selected runtime, generation and process-run ID. This uses
the same one-shot pidfd SIGTERM logic. The new worker drains its own entered
correction thread and closes its listener, then writes a distinct
`maintenance-terminal.json` bound to its authorization, scope and exact lifetime.
Only that receipt plus OS exit permits `MAINTENANCE_STOPPED`. This proves local
maintenance closure, not resolution of any old effect. Stale receipts, an
unobservable lifetime or a crashed child without closure block a successor.

A new explicit maintenance start after that verified local closure creates one
fresh generation within the same still-current job authorization; it does not
replay an ambiguous publication. Replayed old STOP fences cannot stop the new
worker. Use `get` with the original operation ID and current Supervisor incarnation
for local readback. Container shutdown follows the maintenance-specific stop path.

There is deliberately no exit-to-normal switch. A later official, explicitly
authorized reconciliation must account for old external effects and durable work
before removing suspension; missing counters cannot supply that proof. This
change supplies a usable bounded maintenance activation, not permission to edit
live files, force-clear history, start old runtime code, or reopen global work.

Run `bash scripts/test.sh --ci-tests-only tests/test_release_maintenance.py
tests/test_legacy_release_recovery.py`. The synthetic installed-runtime fixture is
credential-free and uses the unchanged production READY reader; it is not evidence
about a live incident volume. The real local-control warm/start/stop/restart test
requires Unix sockets and normal local pidfd/process inspection support. CI must
also run the existing authenticated management/guidance and Supervisor boundary
tests against the committed source before any controlled live application.
