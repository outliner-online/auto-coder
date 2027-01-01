# Development controller socket

An enrolled Linux operator can inspect a product Issue, submit it through
ordinary development processing, retry PR creation for a retained push,
check broker readiness or process a retained PR without merging.
One persistent systemd socket starts a separate nonroot controller process
per request. The host fixes the repository, worker environment and operator
UIDs. The operator needs the installed client and access to the operator
socket. Keep the operator out of the controller and broker groups.

## Operator commands

Install this function in the operator profile, adjusting the interpreter to
the protected installation. The client uses the socket in its working directory.

```sh
ac_issue() (
    cd /run/ac-operator || exit 1
    exec /opt/ac-venv/bin/python -I -B -m auto_coder.development_controller "$@"
)
ac_issue inspect 42
```

### Checking readiness after recovery

Run the local check as the nonroot controller with its configured broker
socket path, peer UID and pinned image.

```sh
/opt/ac-venv/bin/python -I -B -m auto_coder.development_controller ready-local
```

An enrolled operator can run `ac_issue ready` to make the same check through
the controller. Both commands take no arguments. A bounded Unix stream
connection and a matching Linux `SO_PEERCRED` UID return `ready` and exit 0.
A missing or stale listener, configuration error or peer mismatch returns
`unavailable` and exit 1. The controller closes the connection without
sending any broker bytes. The check requires no App credential or database.

The host owns recovery and socket exposure. Readiness reports peer identity
at the time of the connection. Pauses, session resumption and work admission
remain under their existing controls.

### Inspecting and submitting Issues

Check the returned repository and Issue. For candidate discovery, read
`work.generation`, `held`, `specification_pr`, `result_sha` and the adoption ID.
The join follows the work row's adoption for this repository and Issue.
A held amendment can leave a previous adoption visible. Inspection grants no
authority. Missing work gives `null`. Each retained local implementation in
`jobs` shows its job ID, execution incarnation, attempt, backend category,
state, invocation outcome, completed push SHA, PR dispatch state and associated
PR number. A settled execution can have a failed invocation. A completed
invocation can still be awaiting publication. Unknown identifiers are omitted
as nulls and other backend names are grouped as `other`. The controller never
forwards hold messages, prompts, diagnostics, raw receipts or credentials.
The two read-only SQLite snapshots are independent. A missing or unreadable
store returns `unavailable` for its section and a nonzero exit.

For an ordinary implementation on the assigned route, run

```sh
ac_issue submit 42
ac_issue inspect 42
```

Submit invokes `process-issues --repo owner/product --only https://github.com/owner/product/issues/42 --no-auto-merge --disable-webhook`
and reads its private [explicit result file](explicit-single-target-outcome-reporting.md).
The existing checkout lock, adoption and ownership checks, assignment, runner
and settlement rules apply. A missing assignment returns `route_unavailable`.
An Issue that would take another route, including an unassigned difficult
Issue, defers before provider dispatch. The ordinary ownership service records
that no provider started. Once the route is eligible, submit again on the
same adoption without force or retry. This applies only to a confirmed
non-start. Submit never adds a selector or an approval step.

For a completed implementation with unresolved PR creation, compare the
original completed push to the intended full lowercase SHA. One explicit
request authorizes one reconciliation or retry.

```sh
ac_issue retry-pr 42 --expected-head "$EXPECTED_HEAD"
ac_issue inspect 42
```

The controller resolves exactly one completed push for the Issue and head.
The one-use host decision binds the kernel UID, repository, Issue, job ID,
execution incarnation and head. It rechecks that selection when #3551 asks
for the operator identity. The audit identity includes the UID and a digest
of these coordinates. The production finalizer checks the retained result,
owner, adoption, route, remote branch and existing PRs. It may reconcile a
late exact PR without sending. A pending or indeterminate dispatch can have
reached GitHub. A failed dispatch is a distinct state. The controller never
rewrites receipts to change eligibility or repeats implementation or push.
A build missing the #3551 finalizer or publisher reports `retry_unavailable`.

### Processing one retained PR

Use the original publication's PR number, for example `ac_issue review-pr 17`.
This invokes ordinary [review without merge](review-without-merge.md) with the
controller App and a private result file.

```sh
auto-coder process-issues --repo owner/product --only https://github.com/owner/product/pull/17 \
  --review-without-merge --no-auto-merge --disable-webhook --result-file "$private_result"
```

The controller looks for one retained Issue job for this PR in the service
repository. It checks the job's recorded OpenSandbox dispatch and any bound
broker route before requesting the App credential. Missing, ambiguous or
mismatched evidence returns `route_unavailable`. The ordinary PR processor
then verifies the publication, adoption, ownership and current PR state.
Eligible failed CI or review corrections use the
[retained session](opensandbox-issue-implementation.md#retained-sibling-identity).
`review-pr` also accepts an empty ordinary backend pool with a dedicated
no-edit backend. Pending checks, pauses and duplicate suppression still apply.
If the PR closes during review, the controller skips checkout restoration.

Only an ordinary explicit result matching the repository, target type and
integer number can report `success`. Review can return `deferred` while a
correction awaits validation or when it reaches the merge prohibition. The
client exits zero for the command's expected result (`ready`, `inspected`,
`success` or confirmed `published` with a PR number).

For `unconfirmed`, a lost connection or a timeout, inspect again and check the
native finalization trace and private receipts. A disconnected request may
still finish. Never loop on submit or retry. If a PR was accepted but settlement
is pending, let ordinary reconciliation finish. For a new explicit retry,
check the same retained execution and head again. No automatic replay occurs.

## One-time controller host provisioning

Use the [example files](../../examples/development-controller/) on the existing
development controller host. No container management access is needed.

1. Install the reviewed package and locked dependencies in a protected virtual
   environment readable by both accounts. Use the existing nonroot controller
   account and broker-client group. Make a dedicated `ac-operators` group and
   add only the intended operators. Record each actual nonzero numeric UID
   using `id -u ACCOUNT` on this host. Set `OPERATOR_UID` to that UID as mapped
   in the service's user namespace. Refresh group membership by logging in
   again. Never enroll a job identity, a proxy or a shared unmapped UID.
2. Adapt the service's user, groups, interpreter, working directory and writable
   paths to the original worker. Use its controller-only, writable product Git
   checkout with canonical origin, normal base branch and `scripts/test.sh`.
   Keep the original absolute HOME, runtime root, locks, retained workspaces,
   database files and logs. Provide a private temporary directory. Preserve
   the original peer UID mapping and broker socket path in the service namespace.
   A read-only recovery checkout or a fresh HOME cannot serve ordinary work.
3. Copy `controller.env.example` to a protected host file. Set the repository
   and operator UID. The example passes `--operator-uid ${OPERATOR_UID}` to
   `serve`. Repeat `--operator-uid NUMBER` in the root-owned service
   for additional operators. Use the existing controller's protected
   `~/.auto-coder/config.toml`, `llm_config.toml`, repository overrides,
   backend prerequisites and Git author and helper configuration. Keep local
   `.env` and checkout `.auto-coder/{config,llm_config}.toml` absent. Leave
   `AUTO_CODER_CHANNEL` unset. Neither jobs nor operators may write the worker
   checkout, runtime, interpreter, units, helper or configuration.
4. Configure the [controller App](controller-github-app-authentication.md)
   for both product and specification repositories, the readable App key,
   distinct reviewer App identity and approved repository-scoped Git helper.
   Publication uses the controller App. The service passes a fresh installation
   token to Click in memory for submit and review startup. Keep personal tokens, GitHub
   CLI logins and operator credential files out of the controller entirely.
   The request carries the action, a target number when applicable and the
   expected head for `retry-pr`.
5. Preserve the broker socket, UID and digest-pinned image. Select
   `codex-opensandbox` in the service repository's protected backend
   configuration. The broker enforces its provisioned scope. Keep the
   existing workload isolation, Git write enablement, network controls
   and retained sessions. Jobs receive no controller files, operator socket,
   Docker socket or privileged capabilities. The broker bounds job time to
   60–7200 seconds with a further 60 seconds for handoff. The example allows
   three hours for startup, work and publication. The client waits one extra
   minute. Request framing has a separate five-second deadline.

After editing the example copies, a host administrator can provision them
from the prepared directory with the following commands. Supply the reviewed
environment as `controller.env` and ensure its referenced Git config exists.

```sh
install -d -o root -g root -m 0755 /etc/ac-operator
install -o root -g root -m 0600 controller.env /etc/ac-operator/controller.env
install -o root -g root -m 0644 ac-operator.socket ac-operator@.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now ac-operator.socket
stat -c '%U %G %a' /run/ac-operator /run/ac-operator/controller.sock
```

Verify the root-owned directory has no group or public write access and the
socket shows `root ac-operators 660`. The service reads Linux `SO_PEERCRED`
on the accepted stream directly. The host PID can appear as zero in a
private PID namespace. Only the enrolled nonroot peer UID identifies the
operator. An unenrolled peer receives `operator_unavailable`
even with group access. Verify `inspect` in the operator login. A repository
or UID change in the environment file takes effect on the next activation.
Reload systemd after unit edits. Remove group access and enrollment before
UID reuse. To retire the interface, disable and stop the socket, let accepted
requests finish and retain the controller state.

## Verification

On nonroot Linux with pathname sockets available run
`bash scripts/test.sh --ci-tests-only tests/test_development_controller.py -q`.
The socket cases use a real client, accepted Unix stream and separate service
process. The temporary broker listener receives EOF without any request bytes.
See [dashboard observability](../dashboard-observability.md#development-opensandbox-issue-execution-3499)
for route and publication traces. Inspection and readiness start no processing stage.
