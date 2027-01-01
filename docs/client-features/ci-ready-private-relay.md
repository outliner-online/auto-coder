# Private CI readiness relay

Management reads [worker CI decisions](worker-ci-readiness.md) over the
[version 1 private bridge](management-worker-private-network.md). The relay
sends no requests on construction or discovery. Subscription setup reads a
watermark. Active delivery can read pages and check each pending event
against the worker immediately before sending. Only the trusted
[worker registry](management-multi-worker-registry.md) supplies the target,
repository, channel, instance, address and machine credential.

## Reading and resuming

* `CIReadyRelay(target_id).watermark()` returns an opaque source ID and the
  last committed sequence. A new subscription starts **after** that point.
* `read(source_id, after, limit=50, wait_ms=0)` returns up to 50 contiguous
  events starting at `after + 1`, including temporarily fenced decisions.
  The page watermark is the highest committed sequence. Persist only the last
  returned sequence together with the pending records. For example, when a
  page from 7 returns events 8 and 9 with watermark 12, resume from 9.
* `current(source_id, event)` checks the original sequence, event ID, UTC
  occurrence time, repository, PR number and full head SHA. For
  [specification events](specification-pr-events.md) it also checks the
  kind, paired repository and exact list of work Issues. A negative result
  gives no send authority. It leaves independent PRs available. A new
  invalidation can arrive after a positive response. The recipient must
  recheck the revision before acting.

The 32 lowercase hexadecimal source ID binds the worker's retained stream to
the exact management registry entry. Intact worker restarts can resume after
a fresh binding. A different target, replaced stream or changed registry
binding cannot adopt the old cursor. An event ID has the prefix `evt_` and
32 lowercase hexadecimal digits. The worker supplies its immutable time,
for example `2026-12-20T06:55:40.123456Z`. A missing or malformed response,
unknown event, gap, timeout or failed identity check raises `ReadyUnavailable`.
Keep the existing cursor and retry from there when continuity is available.

## Trust boundary and limits

Each call begins with a signed `GET /v1/supervisor?projection=ci-ready`
identity read. The next signed `GET /v1/ci-ready` selects exactly one of
`watermark`, `read` and `current`. A final signed request checks the binding
again, even for an empty page. For a positive confirmation this last
request also verifies the exact event again. The manager checks fresh
request IDs, timestamps, response signatures and both process identities.
The Supervisor verifies the PID, Linux start token and deployment before
and after the private Unix socket read. The worker rejects reads during
startup and drain. Its reader comes from the serving engine's retained
invalidation queue. An unavailable writer or replaced database file closes
that read path. The source and requested operation must match all the way
back to management.

The manager serializes calls per target with at most three waiting callers,
a 1.5-second admission limit and a five-second total budget. It allows four
calls per second on average and a burst of eight. The Supervisor admits one
readiness request at a time and reserves 512 of its 2,048 nonce slots for
other work. An empty page can wait up to 1,000 ms, checking local SQLite at
most eleven times. The worker allows 1.5 seconds for a response and retains
its single slot until the underlying read finishes. No lifecycle lock or
worker operation queue is involved.

## Deployment and scope

The manager, image-installed Supervisor and worker all need this projection.
Updating the staged worker alone leaves older Supervisors unable to answer.
Mixed versions and workers without `AUTO_CODER_CI_READY_ENABLED=1` report
unavailability. Management preserves its cursor and uses no fallback GET
against GitHub, diagnostics or another target.

Subscriber tokens, callback addresses and secrets stay in management. The
relay has no public route, scheduler, provider, reevaluation or worker
mutation. It reads existing decisions without changing processing admission,
execution traces or dashboard events. Regression tests cover the private
socket in `tests/test_worker_management_bridge.py`, signed reads across
process replacement in `tests/test_worker_supervisor_bridge.py` and malformed
pages in `tests/test_ci_ready_protocol.py`.
