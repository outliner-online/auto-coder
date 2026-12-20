# Management readiness subscriptions

A readiness subscription belongs to one authenticated project, user, OAuth
client, resource and original grant. Management uses `auto-coder.read` and the
same live `INSPECT` decision as [target discovery](management-runtime-mcp.md).
The owner selects a configured `target_id` and optionally one positive integer
`pr_number`. Management resolves the fixed repository and physical bridge.
An alias remapped to another worker cannot carry its old subscriptions across.

The owner also supplies a [public HTTPS callback](management-event-callback.md) and a Standard Webhooks
`whsec_` signing key. Management validates the destination and the filters
before requesting a signed verification challenge. It rechecks the original
grant, current Firebase identity, local operator and target policy before
activation and each delivery attempt. A disconnected client, expired or
revoked grant, disabled account, missing policy or unavailable authority stops
new sends. Access-token rotation within the same grant preserves ownership.

## Lifetime and changes

An omitted or null `ttlMs` requests the server default of one hour. An
explicit positive integer is capped at 24 hours. The original grant deadline
always applies. The granted deadline can fall after the current access token
expires. Refresh with a current access token before the subscription expires.

The opaque subscription ID is stable for the owner, event, canonical filter
values and exact callback URL. Changing object key order has no effect.
Refresh verifies the destination, preserves the activation watermark and
replaces the active revision. For a replacement signing key, the old key may
also sign during the first five minutes, ending sooner if either subscription
deadline arrives. A further rotation retains only the immediately preceding
key during its overlap.

Remove by sending the original event name, filters and callback URL under
the same owner. No signing key is needed. Repeating removal is harmless.
Removal clears the stored endpoint and keys and advances the revision. A
challenge already in flight cannot restore the old activation. A subscription
created after removal or expiry starts at a fresh worker watermark and
cannot inherit old pending delivery rights.

## Storage and operations

Keep `event-subscriptions/` under the management state root private to the
management service account (mode 0700). Its `subscriptions.sqlite` database
(mode 0600) contains sensitive endpoint URLs, signing keys and the opaque ID
key. Protect it and any backups like other credentials. It stores no bearer
or refresh tokens. Loss or replacement of the open store stops authorization.
Never copy this database into a worker image, a repository or diagnostics.

The subscription service has no command or deployment rights. No public
route or outbound delivery starts by provisioning the store alone.

Exercise the real OAuth boundary, controlled HTTPS receiver and independent
SQLite connections in an isolated checkout.

```sh
INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only -q \
  tests/test_management_oauth_grants.py tests/test_management_targets_discovery.py \
  tests/test_management_event_subscriptions.py
```
