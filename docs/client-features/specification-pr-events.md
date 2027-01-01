# Registered specification PR notifications on an existing subscription

The [MCP Events profile](https://developers.openai.com/plugins/build/mcp-events#send-an-event)
requires the webhook name to match the subscribed event and the data to fit
its payload schema. Management accepts one name in `events/subscribe`.
`SubscriptionStore.identity` includes that name, the authenticated owner,
target, optional PR and exact callback. A second name would change identity.
The signing transport verifies endpoint control and signs the bytes. It
cannot authorize another event name or change a provider registration.

The [catalog](management-mcp-events.md) therefore keeps the original
`pr.ci_ready` name and arguments and describes two closed payload shapes.
The original three-field data object remains a product CI verdict. Check
`data.kind` **before** interpreting the PR number. The following example is a
request to inspect a specification head. It says nothing about CI.

```json
{
  "eventId": "evt_0123456789abcdef0123456789abcdef",
  "name": "pr.ci_ready",
  "timestamp": "2026-12-20T06:55:40.123456Z",
  "cursor": null,
  "data": {
    "kind": "spec_pr.created",
    "repository": "example/product",
    "specification_repository": "example/product-spec",
    "issues": [17, 19],
    "pr_number": 61,
    "head_sha": "2222222222222222222222222222222222222222"
  }
}
```

For `spec_pr.created` and `spec_pr.updated`, the PR and SHA belong to
`specification_repository`. The work Issues belong to `repository`.
Verify the signature and deduplicate on subscription ID and event ID.
Using independent read access, recheck the native open PR, exact current
head, registered role and Issue set before inspecting `changes/<issue>.md`
at that SHA. Stop on stale, missing or conflicting evidence. No callback
grants review, approval, merge, write, deployment or worker permissions.

## Explicit authorization

Keep this extension off until the subscriber approves both repositories,
understands the two shapes and authorizes the existing conversation to
receive them. A client pinned to the old closed schema may reject new data.
There is no protocol guarantee that Dot refreshes a cached schema in place.
A new name, a forged CI result or an additional subscription is not a fallback.

* Configure the [existing worker and management relay](ci-ready-delivery.md)
  in an approved test environment first. Use compatible worker, Supervisor
  and management versions together. Set the worker's
  `AUTO_CODER_SPEC_PR_REPOSITORY` to the exact canonical specification name.
  `AUTO_CODER_REPOSITORY` must equal the canonical product. Use that same
  environment, home and invalidation database for controller publication
  including `management submit-work` and `management amend-specification`.
  The worker must have initialized its delivery ledger before publication.
* On management, `AUTO_CODER_SPEC_PR_EVENTS` is a JSON array of approved
  rows. Each row contains the existing subscription ID, activation ID,
  target alias, product and specification names in that order. For example,
  `[["sub_<opaque>","<activation>","dev-worker","example/product","example/product-spec"]]`.
  The operator can obtain the non-secret descriptor from
  `SubscriptionService.active(target_id)` or this parameterized, read-only
  projection of the private management database. Bind the approved ID and
  current Unix time locally. Never export records, keys or callback URLs.

  ```sql
  SELECT id, json_extract(record,'$.delivery.activation_id'), target,
         json_extract(record,'$.delivery.repository')
  FROM subscriptions WHERE id = ? AND expires > ?
    AND json_type(record,'$.delivery.pr_number') = 'null';
  ```

* Missing or conflicting grants for the ID deny spec delivery. A product
  PR filter excludes every spec occurrence, even the same PR number.
  All existing OAuth, inspection, physical worker binding, callback, lease
  and revision checks apply. A normal refresh retains the activation.
  Expiration or removal ends its authorization. No new subscription or
  client filter is created. Remove the row and reload management to revoke
  the extension. An already transmitted request can still arrive.

## Evidence and recovery

Publication uses the existing strict native readback and confirmed
[role](workflow-pr-role-bindings.md), including recovery and amendments.
The [registered observer](registered-planning-pr-observation.md) supplies
subsequent changes without a new GitHub poll. An older registered PR first
seen without publication evidence establishes a baseline. Comments, checks
and repeated observations of the same head produce no occurrence. A verified
return from A through B to A is a new occurrence. Cleanup and unrelated PRs
provide no authority.

The worker retains a per-binding observation token and the event in the
native readiness ledger. Refresh withdraws the old proof before network I/O.
Failed reads, late results, changed native receipts and a closed or merged
PR cannot release the prior proof. After a worker restart a fresh read is
required. Proof expires after 120 seconds without verification. Currentness
also checks the active role and every member's recorded pair locally.
A remote change can race the last observation. Groups whose decimal Issue
numbers separated by dots exceed 560 characters are refused to fit the
private 1,024-byte confirmation query. No partial member list is sent.

### Head updates during publication

For an enabled pair, the publisher records the expected parent SHA in
SQLite before sending the branch compare-and-swap. This invalidates older
read tokens. The parent supplies a baseline only when the binding has none,
including after a failed first read. If the publisher cannot persist the
fence, it stops before sending the write. Restore access to the existing
ledger and retry the same publication.

Ordinary planning reads can still complete while the publisher holds its
per-binding lock. They cannot restore delivery or publish an update during
that write. The publisher clears the fence with its confirmed native
readback in the same transaction as the event. After interruption or a lost
reply, a fresh registered observation begun after the publisher releases the
lock can also confirm the changed head. The fence survives restart. Seeing
only the old parent cannot rule out a delayed write and keeps delivery
suspended. No timer releases the fence. Product CI remains independent.

The existing forward-only cursor, pending queue, signed retries and
[acknowledgement rules](ci-ready-delivery.md) apply to both shapes. A
superseded head can be suppressed before its first send. There is no
historical replay after gaps or missing authority. Delivery diagnostics are
management-only. These notifications do not change worker processing,
admission, provider routing, execution traces or dashboard projections.

## Real canary for an authorized operator

1. Keep Beta paused. Use a dedicated non-production target, product Issue,
   paired test repository and an already subscribed test Dot. Require an
   open review window so the canary cannot auto-merge. Record the original
   slot count, subscription ID and activation privately. If there is no
   eligible approved target-wide subscription, stop.
2. After separate rollout approval, confirm the same alias with
   `auto_coder_targets` and the two shapes with `events/list`. Apply only the
   exact consent above. Do not subscribe, unsubscribe or replace a callback.
   Confirm the conversation will branch on kind and perform read-only review.
3. Submit the dedicated Issue through the ordinary controller. Compare
   the registered PR, Issues and live SHA with the signed creation and
   the actual Dot wake. Wait for that evidence before making one authorized
   real change on the same PR. Verify a distinct update ID, new SHA and
   second wake on the original subscription. Repeat with an authorized
   amendment if available.
4. Complete required CI on a test product PR. Verify the original three
   fields and a CI wake on the same ID. Recheck the slot count and
   activation. Record only redacted times, event IDs and test identities.
   A 2xx without a matching conversation wake is inconclusive. If the
   provider enforces the old schema, disable the extension and report
   the incompatibility without allocating another slot.
5. Repeat an observation and redeliver a test webhook. Confirm no duplicate
   review. In the isolated fixture withhold delivery until the head changes,
   then verify the stale head is suppressed. Check an unrelated PR, a
   cleanup PR, an unapproved pair and revoked test read authority. Require
   no unauthorized receipt or review. Restore only the test configuration.
   Leave Beta paused pending its separate operator decision.

Local regression coverage uses real Git histories, an isolated OAuth service,
the signed loopback bridge and independently verified HTTPS posts in
`tests/test_specification_events.py`. It cannot establish a live provider wake.
