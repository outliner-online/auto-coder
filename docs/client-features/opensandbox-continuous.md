# Continuous OpenSandbox assignments in development

Use a dedicated development repository worker, its persistent local-job
and managed-work stores, and a dedicated broker. Leave `AUTO_CODER_CHANNEL`
unset. The [fixture procedure](opensandbox-operator-broker.md) still accepts
one pinned Issue and revision. Keep the trial's state, worker and broker
separate. No existing fixture journal is imported into continuous operation.

## Selection and authority

Select `codex-opensandbox` or a named alias in the repository's effective
`[backend]` policy. Configure the broker socket, UID and digest-pinned image
as described in the [Issue setup](opensandbox-issue-implementation.md).
The broker's repository and continuous deployment settings determine which
assignments it can accept. Use the ordinary daemon and implementation slots.
There is no worker-side Issue or repository selector.

Ordinary dispatch and ordinary operator Retry use their configured backend
policy. Difficult Issues and Cloud follow-up keep their independent eligibility
rules. The Issue stage, family and predecessor gates,
managed adoption, repository pair, destination, generation, dispatch
incarnation and active execution remain authoritative. Both repositories
must have distinct positive native IDs in the resolved pair. The authenticated scope response identifies a continuous broker. A local offer pins
the broker socket, UID and image with the repository in `opensandbox_route`.
Unentered work can resume through the same durable job. A missing or changed
route cannot send it to another provider or turn a fixture into a continuous
job. The worker rechecks authority after exporting the private workspace
and requires an uncached destination tip equal to its pinned commit.

The broker accepts the authenticated worker UID as the authority for these
live reads. The worker and broker must use the same code. The continuous
v6 execution header adds `admission` and `admission_digest`. It carries the
job kind, provider, adoption ID, upstream attempt and incarnation, execution
ID, input digest and admitted repository pair and destination for Issues.
Review corrections use the repair incarnation and allowance generation in
their upstream incarnation. They have no separate implementation slot ID.
The broker recomputes the existing local offer ID and echoes the digest of
the complete header, excluding the digest field itself, in the verified start
frame, provisional result and completion receipt. The digest correlates
frames. Peer authentication and the controller's live checks
supply authority. The [dependency stock](opensandbox-dependency-stock.md) checks and
[CI diagnostic revalidation](opensandbox-issue-implementation.md#exact-ci-diagnostics-for-the-continuing-session)
remain mandatory when applicable. The existing pinned source pack, workload checks,
acceptance profile, sparse import and two acknowledgments still apply.

The retained-session PR locator reads only local publication records for the
exact repository and PR. A continuation requires a unique settled implementation, matching commit,
push, PR, association and session effects, current managed role and adoption,
matching dispatch, an open native target, and current evidence of failing CI,
an actionable review correction, or a merge conflict. The original publication is immutable. The
[first correction rules](opensandbox-issue-implementation.md#first-repair-after-a-direct-branch-advance)
apply, including the verified direct-child exception. Native CI, review and
merge-conflict corrections compete for one exclusive lease per assignment. The first
continuation retains the original 24-hour admission window.
[Subsequent corrections](opensandbox-issue-implementation.md#subsequent-ci-and-review-corrections)
require a settled publication chain and the complete ordered native history.
The authenticated header carries the ordered public receipts in
`repair_history` after the first correction. The admission digest includes
these receipts. Private thread and turn IDs stay in the broker journal.
An empty CI turn contributes a receipt with identical admitted and resulting
heads. The [operator follow-up command](opensandbox-issue-implementation.md#operator-follow-up-in-the-retained-pr-session)
can use that settled turn at the exact current PR head.

An [explicit PR repair resubmission](operator-pr-repair-resubmission.md)
can use this broker to start a fresh sibling for the admitted PR head.
It uses the same fresh allocation and network proof path and the pinned
repair acceptance profile. The authenticated header carries the PR number
and its current work branch. This lease belongs to the resubmitted PR job
and cannot bind or resume an Issue session. Ordinary Issue-backed admission
uses its own settled turns to check for consumed CI failures, regardless of
which alias the explicit submission selected. Ordinary Issue-backed
continuation can cross consecutive one-shot publications on the same PR
and branch, including synchronous repairs. The worker attests the shared
publisher's settled receipts. The broker also checks receipts for its own
leases, and the worker and broker verify the final commit and tree before
native entry. The worker checks protected paths across every verified hop,
including paths restored to their original content by a later repair.
The intervening publications contribute branch ancestry.
Each session retains its own native turn history.

Ordinary [merge-conflict repair](merge-conflict-handling.md) uses the same
durable PR ownership, broker assignment and ordered native history. The
controller pins the current base branch tip and PR head before admitting the
job. A dirty merge sends the staged tree with conflict-specific admission
and resumes the retained native session. A clean merge uses the controller
publisher and a cleanup-only receipt without entering the native session.
Before Cloud routing, local admission and queued editor entry, the worker
checks the durable owner. Missing, changed or conflicting ownership or broker
routing defers the repair and cannot transfer it to a replacement editor.
Changing the ordinary backend policy leaves the retained owner in place.
A confirmed local implementation role without matching job evidence also
defers repair.

## Broker and host integration

Use the [closed-bridge requirements](opensandbox-operator-broker.md#closed-bridge-development-transport)
with `--continuous --retain-codex-session --retain-failed-sandboxes` and
omit `--issue` and `--revision`. Keep the exact `--repository`, worker UID,
digest-pinned image, lifecycle endpoint, private Codex home, verified
controller, protected test profile with distinct implementation and repair
cases, and any prepared stock pins. Configure `--closed-bridge-receipts`
with the protected root and `--closed-bridge-broker` with the full trusted
broker container ID. Continuous mode rejects the fixture's fixed
`--closed-bridge-network` and `--closed-bridge-subnet`. Retain the same
private state directory, registered broker and service configuration
across restarts. A replacement broker ID requires separate qualification.
As in fixture mode, startup refuses an occupied socket path. After an
unclean stop the operator must verify the old process has exited and
clear any stale socket before restarting. Keep the journal intact.

The controller CLI release is a runtime compatibility check. It is excluded
from the permanent journal identity. Restarting with a newly verified
official stable controller preserves pending cleanup, original publications,
thread identities, deadlines and lease ownership. The broker still requires
the [controller and executor readiness checks](opensandbox-operator-broker.md#codex-runtime-compatibility)
for every turn. An executor reporting another release cannot start a turn
or consume the native continuation. Reopening the journal and accepting a
lease alone do not establish runtime compatibility.

The exact workload image digest remains part of the service identity.
A new image requires a separate broker state directory and route for new
work. Keep the original service and compatible runtime available for its
retained jobs. There is no cross-image session transfer or automatic downgrade.

### Resource admission

Configure `--sandbox-cpu`, `--sandbox-memory-gib` and `--resource-pool`
using the [shared host budget](opensandbox-operator-broker.md#workload-resources-and-host-capacity).
The host still hashes the exact `continuous-v2:` identity defined below.
The broker separately pins `resources-v1`, the canonical pool path,
CPU count, GiB limit and budget object in `broker_scope.resources` on
the same journal row. Verify the resource plan independently of the
network registration. The host receipt proves no resource capacity.
An older journal without the profile cannot authorize new allocations.
Preserve the original deployment for its retained work.

The initial lease and session claim precede resource booking. Only a
booked original reaches `reserved` and requests its own network. The
create checkpoint requires both the active booking and pinned network.
An unsent reservation can release capacity without recycling a network ID.
A repair reactivates only its original booking at `resume-check`. A
confirmed pause releases CPU and retains memory. Verified deletion
releases only that original label's memory. No resource check substitutes
for host isolation, live authority, prepared stock or test acceptance.

### Host integration required before enabling continuous mode

The independently qualified #3515 host watcher
reads one registered assignment from the shared journal and produces the
evidence below. Keep continuous dispatch disabled until the independent
#3523 allocator, scoped ordinary service, generation writer and watcher
have passed root qualification together. The broker consumes the proofs.
Neither the broker, controller nor model receives a management socket,
Docker privileges or the host registration directory.

The host must enforce isolation **from creation through deletion**, including
the interval before inspection. The allocator must arrange that the
authenticated lifecycle create with metadata `autocoder-lease=L` is born
on the assigned dedicated bridge or in complete isolation pending attachment.
It must reject foreign, repeated or expired allocations. A shared default
job network followed by a later detach is unsafe. Keep each bridge internal,
addressless on the host and exclusive to the trusted non-forwarding broker
and its one assigned job. Fence cross-bridge traffic and job access to
broker services. Maintain these conditions across concurrent changes,
pause, resume and restart. A receipt alone cannot enforce them.

### Exact host protocol

Use one private host registration per original label `L` (32 lowercase hex).
The service lock and SQLite journal stay at `<state>/broker.lock` and
`<state>/leases.sqlite`. Read only that label's broker-owned 0600 JSONL
requests under `<state>/L/`. Publish immutable files atomically without
replacement under `<receipts>/L/`. Files and directories through the root
must be root-owned and protected against group or other writes. The broker
accepts only exact objects up to 8192 bytes with unique keys. Hash the
exact bytes with SHA-256, lowercase hex. Keep private host audit data
outside this tree.

1. **Reservation before create.** Read `network-request.jsonl`. Its exact
   keys are `scope_sha256`, `job`, `incarnation`, `admission_digest`,
   `label`, `broker` and `image`. Independently verify the broker lock
   holder and launch plan. Compare the digest of the exact UTF-8
   `broker_scope.identity`, including the `continuous-v2:` prefix and the
   JSON serialization in `_open_journal`. Check the active, unexpired
   `reserved` original lease, empty sandbox, job, incarnation, assignment
   digest and corresponding unspent session reservation. The host chooses
   the bridge. Publish `network.json` with those seven verified fields
   plus `network` (full 64-hex Docker ID), `subnet` (canonical private
   IPv4 CIDR), `broker_ip` (usable broker address on that bridge) and
   `registration_sha256` (digest of the private immutable host registration).
   Publish only after the allocation fence is in effect. The broker
   atomically pins this evidence in `assignment_networks` before creation.
   Within a journal, network IDs, registrations and overlapping subnets
   cannot be recycled, even after retirement. Plan the address pool accordingly.
2. **Running.** Keep the #3515 `closed-bridge-request.jsonl` and
   `closed-bridge-repair-request.jsonl` payloads and the protected
   `attachment.json` and `repair-G.json` schemas unchanged. The original
   generation is L. A repair uses the broker's fresh random
   `repair_generation` G and its own `repair_lease`. Join the active
   `pending` lease to L, the original sandbox, registration, job,
   incarnation and assignment. Require the exact `network_phases` lease
   and generation with no admitted digest. Check the initial reservation
   or the attached unspent repair, no pending pause or cleanup for this
   assignment and the original receipt hash on repair. Preserve the
   producer's authenticated lifecycle, Docker, route, kernel, workload,
   port refusal, request freshness and durable one-attempt checks.
   Recheck this assignment before publication. Other assignments cannot
   supply or invalidate its authority.
3. **Paused.** Before resume or merge deletion, read the latest
   `closed-bridge-paused-request.jsonl` record. It has the first eleven
   fields in the table below. Require the exact `resume-check` repair
   lease or the original lease with a matching pending merge cleanup.
   Verify the original registration, pinned attachment and both peers
   against fresh authenticated Paused state and host inspection. Never
   start a paused job to probe it. Answer the fresh random challenge
   within 20 seconds with a topology file only. A new check after restart
   uses another nonce. An unsent check can retire without spending the
   continuation. An uncertain resume remains fenced.
4. **Host topology projection.** Independently verify all values and
   install `topology-<generation>.json` last for each phase. Running
   projections must come from the successful #3515 host verification.
   No projection may be synthesized by echoing a request. Preserve
   the initial projection and its bytes for the retained sibling.

| Fields | Required values |
| --- | --- |
| `label`, `sandbox` | Original L and exact native sandbox ID |
| `lease`, `generation`, `state` | Current lease and L or G for `Running`, current lease and challenge for `Paused` |
| `job`, `incarnation`, `admission_digest` | Selected lease's job, incarnation and `assignment.digest` |
| `network_sha256`, `network`, `subnet` | Exact `network.json` digest and observed full bridge ID and CIDR |
| `attachment_sha256` | Original `attachment.json` digest |
| `phase_sha256` | Running repair receipt digest, otherwise the original attachment digest |
| `members` | Complete observed object mapping exactly the registered broker and physical job container full IDs to their distinct IPv4 addresses |

Missing initial or running evidence waits within the job deadline.
Contradictory observations refuse the operation. Every guarded data-plane
request rechecks the reservation, receipt, topology and authenticated
native identity. Containment can still pause a known allocation without
data-plane access. The broker tracks spent native resumes per
original lifecycle label. Each lease has a fresh host phase generation.
The broker requires matching attachment and topology pins for that lease
before consuming a resume. The watcher rechecks accepted proofs on every
subsequent resume and cleanup. An unsent resume can restore only the last
accepted lease after verified containment. Pausing releases the original
CPU booking and keeps its memory booked. A topology nonce grants no new
turn or publication authority.

The broker reserves the initial session and lease in one SQLite transaction.
At most one active lease owns an Issue. Duplicate jobs, incarnations,
nonempty execution IDs, original branches, native threads, PRs and original
sandbox IDs cannot be shared. Recovery retires unstarted reservations and
uses exact label discovery after create intent. Unknown creation, resume
or pause remains fenced to the affected Issue. The sweep excludes live
operations. Only [confirmed managed merge](opensandbox-retained-merge-evidence.md)
can authorize destruction of an accepted sibling. Local staging clones
retain their [existing reclamation policy](local-job-workspace-retention.md).
Ordinary reviewer execution remains a separate workspace responsibility.
This listener rejects ordinary review frames and never lends a retained
implementation sibling to a reviewer.

## Verification boundary

Run `bash scripts/test.sh --ci-tests-only tests/test_opensandbox_continuous.py tests/test_opensandbox_session_publication.py`
for isolated worker, journal and publication coverage. For live qualification,
root must independently verify two genuinely eligible Issues under one
unchanged worker and service, distinct job and lifecycle ownership, both
native PR associations and the original thread's first real correction.
For a later correction, verify independent authority on the current head,
the same sibling and thread, a distinct native turn and the resulting receipt.
Check retained paused identities through restart and exact merge settlement.
No live acceptance, ordinary review transport rollout, Beta or Release
activation follows from the offline tests.
