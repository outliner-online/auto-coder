# PR readiness on the management MCP endpoint

ChatGPT and Dot clients can use the [MCP Events webhook profile](https://developers.openai.com/plugins/build/mcp-events)
on the existing Streamable HTTP `POST /mcp` resource. Every call requires
a current management OAuth bearer token with `auto-coder.read`. Use the same
Host, permitted Origin, negotiated MCP version, JSON content type and
`Accept: application/json, text/event-stream` as the [runtime tools](management-runtime-mcp.md).
Responses carry `Cache-Control: no-store`.

## Discovery

When a subscription service is available and the reader can inspect at least
one enabled target, `initialize` adds `"events": {}` to the existing
`result.capabilities`. All existing tools and their authorization remain
unchanged. A deployment without an event service omits that capability and
returns JSON-RPC method not found for the event methods.

Call `events/list` with empty parameters. The catalog fits in one page.
An eligible reader receives this definition in `result.events`. A reader
with no available target receives an empty array.

```json
{
  "name": "pr.ci_ready",
  "description": "Without kind, required product CI passed. Explicitly authorized target-wide subscriptions may also receive spec_pr.created or spec_pr.updated for the paired specification PR. These are not CI verdicts. Recheck the native head before review.",
  "delivery": ["webhook"],
  "inputSchema": {
    "type": "object",
    "properties": {
      "target_id": {"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"},
      "pr_number": {"type": "integer", "minimum": 1}
    },
    "required": ["target_id"],
    "additionalProperties": false
  },
  "payloadSchema": {
    "type": "object",
    "oneOf": [
      {
        "properties": {
          "repository": {"type": "string", "minLength": 1},
          "pr_number": {"type": "integer", "minimum": 1},
          "head_sha": {"type": "string", "pattern": "^[a-f0-9]{40}$"}
        },
        "required": ["repository", "pr_number", "head_sha"],
        "additionalProperties": false
      },
      {
        "properties": {
          "repository": {"type": "string", "minLength": 1},
          "pr_number": {"type": "integer", "minimum": 1},
          "head_sha": {"type": "string", "pattern": "^[a-f0-9]{40}$"},
          "kind": {"enum": ["spec_pr.created", "spec_pr.updated"]},
          "specification_repository": {"type": "string", "minLength": 1},
          "issues": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1, "uniqueItems": true}
        },
        "required": ["repository", "pr_number", "head_sha", "kind", "specification_repository", "issues"],
        "additionalProperties": false
      }
    ]
  }
}
```

Choose a configured alias from `auto_coder_targets`. Management resolves
the repository from that alias and checks the current inspection policy.
Omitting `pr_number` subscribes to all product pull requests on the target.
Only a separately authorized existing activation can also receive
[registered specification occurrences](specification-pr-events.md).
A product PR number always restricts delivery to product CI. The
payload schema describes the delivered event's `data` object. Readiness
applies only to that head. Check live CI, reviews, permissions and the
current head before acting. A subscription or delivery grants no authority
to modify GitHub or operate workers.

## Subscribe and refresh

Send a single JSON-RPC request. Replace the example callback and signing key
with those issued by the receiving client. Keep both private.

```json
{
  "jsonrpc": "2.0",
  "id": "start",
  "method": "events/subscribe",
  "params": {
    "name": "pr.ci_ready",
    "arguments": {"target_id": "beta-worker", "pr_number": 7},
    "delivery": {
      "mode": "webhook",
      "url": "https://receiver.example.com/events/opaque",
      "secret": "whsec_<base64-encoded-signing-key>"
    },
    "ttlMs": 3600000,
    "cursor": null
  }
}
```

Management checks current access and verifies the [signed HTTPS callback](management-event-callback.md)
before activation. Success returns the original request ID and an opaque
owner-bound subscription ID.

```json
{
  "jsonrpc": "2.0",
  "id": "start",
  "result": {
    "id": "sub_<opaque>",
    "refreshBefore": "2026-12-20T12:00:00Z",
    "cursor": null,
    "truncated": false
  }
}
```

Refresh with `events/subscribe` before the UTC expiration in `refreshBefore`.
Use the same owner, event, arguments and callback URL. A verified refresh
keeps the ID and activation watermark. The optional `ttlMs` accepts a
positive integer in milliseconds. Omission or null receives the finite
one-hour default. The server caps grants at 24 hours and the original OAuth
grant deadline. See [subscription lifetimes, ownership and key rotation](management-event-subscriptions.md).

There is no history replay. Omit `cursor` or send null. A fresh subscription
after removal or expiration starts at a new worker watermark. Events missed
during a gap cannot be recovered with an MCP cursor.

## Stop

Use the same owner, event, arguments and callback URL. Omit the signing key.
An initial or repeated removal returns an empty `result` object.

```json
{
  "jsonrpc": "2.0",
  "id": 3,
  "method": "events/unsubscribe",
  "params": {
    "name": "pr.ci_ready",
    "arguments": {"target_id": "beta-worker", "pr_number": 7},
    "delivery": {"mode": "webhook", "url": "https://receiver.example.com/events/opaque"}
  }
}
```

## Refusals and verification

Missing or invalid credentials receive HTTP 401. Insufficient scope and
access denial receive 403. Unavailable authority receives 503. Transport
checks also apply to event requests. Batches and duplicate fields are
refused. Unknown methods return JSON-RPC `-32601` and invalid parameters
return `-32602`. An invalid or unverified callback returns `-32015`
(`CallbackEndpointError`) with a redacted reason. A failed challenge cannot
activate a subscription.

For [worker-backed delivery](ci-ready-delivery.md), opt in on both the
worker and management, reload and rediscover the target. With delivery
disabled the production service omits event methods. Tests can provide a
subscription service through `event_factory` without starting delivery.
This adds no public route, operation tool or GitHub polling schedule.

The expiry/reactivation and live SDK tests wait up to ten seconds for
Uvicorn to report readiness. Short timed thread joins let the server run
even when the test suite mocks `time.sleep`. An early exit or a readiness
timeout fails the test. Subscription expiry still uses the controlled
grant clock, independent of server startup time.

To exercise the HTTP lifecycle against a local TLS
receiver, run the focused tests below. A verified callback demonstrates
endpoint control. Confirming a conversation wake requires a subscribed
client and a real worker decision.

```sh
INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only -q \
  tests/test_management_mcp.py tests/test_management_runtime_mcp.py
```
