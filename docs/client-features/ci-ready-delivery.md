# Deliver worker-confirmed CI readiness

Enable this path only in an approved development environment. Leave
`AUTO_CODER_CI_READY_TARGETS` empty to keep the management adapter disabled.
Enable `AUTO_CODER_CI_READY_ENABLED=1` on the worker and configure its private
bridge, repository and inspection policy. Set `AUTO_CODER_CI_READY_TARGETS`
on management to a comma-separated list of exact configured target aliases
such as `beta-worker`. Reload both services and refresh the development client.
Reacquire `auto_coder_targets` and check `events/list` with a read grant.
Target discovery alone does not prove the worker can supply a watermark.
A new `pr.ci_ready` subscription requires a verified HTTPS callback and a
live worker. Refreshing it retains the original starting position.

## What a receiver can rely on

CI delivery covers one product repository on one target, optionally one PR.
For the explicit extension of an existing target-wide activation, see
[registered specification occurrences](specification-pr-events.md).
Management reads decisions after activation from that worker's private
ledger. Before transmission it checks the worker's current verdict, the
original reader's authority, the subscription revision and its local lease.
Loss of proof prevents transmission. A change after the last check can race
a request already in flight. Always inspect the live PR and current head
before acting. All review and mutation guards continue to apply.

Verify the webhook signature, deduplicate by event ID within the subscription
and acknowledge with 2xx. For example, a delivery body looks like this.

```json
{
  "eventId": "evt_0123456789abcdef0123456789abcdef",
  "name": "pr.ci_ready",
  "timestamp": "2026-12-20T06:55:40.123456Z",
  "cursor": null,
  "data": {
    "repository": "fixture/beta",
    "pr_number": 42,
    "head_sha": "2222222222222222222222222222222222222222"
  }
}
```

The private subscription database commits the stream position and pending
records together. Each activation buffers up to 256 records in pages of 32.
Each enabled target has an independent pool with up to four active delivery
tasks. The two-second management scheduling loop only checks subscriptions
and their private decision views. It adds no GitHub requests, worker jobs or
changes to CI polling. A worker ledger replacement requires a fresh
subscription if the old source can no longer prove continuity.

A 2xx ends delivery. HTTP 410 removes the current subscription. HTTP 413 and
other permanent rejection end that event. Transient transport errors, lost
responses, HTTP 408, 425, 429 and 5xx use delays of 5, 30, 120 and 600 seconds,
with at most five attempts and a one-hour pending lifetime from local intake.
The sender signs again with the same event ID and occurrence time. Missing
authority or currentness defers the decision for 15 seconds within that
lifetime. A crashed sender's lease expires after 90 seconds. Remote receipt
can precede a crash or a lost acknowledgement, so duplicate receipt is possible.

## Development verification

Use an authorized test conversation and PR. Record the baseline worker GitHub
requests with subscriptions disabled. Repeat a normal check completion after
subscribing and compare request counts and the operation journal. Correlate
the worker decision with the delivery log by event ID and verify the exact
signed payload at the receiver. Record a separate timestamp and response
from the conversation. An acknowledged callback alone cannot establish a
conversation wake. Do not publish callback addresses, signatures or tokens.

Repeat with duplicate completions, wrong PRs, failed checks, a changed head,
a revoked reader and a removed subscription. Confirm the conversation stays
quiet. The local test in `tests/test_management_event_delivery.py` exercises
signed intake, normal worker processing against a controlled GitHub transport,
the private bridge and an independently checked TLS receiver. It does not
exercise live GitHub or an external conversation. Delivery diagnostics remain
in management logs. Worker decision traces retain their dashboard ownership.
