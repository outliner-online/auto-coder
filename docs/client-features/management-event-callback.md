# Signed HTTPS callbacks for management MCP Events

`auto_coder.management.event_callback.WebhookTransport` implements the
[OpenAI MCP Events webhook profile](https://developers.openai.com/plugins/build/mcp-events).
The management subscription service must authorize the reader, validate the
event and its filters, and call `verify` before activating a subscription.
Only a previously verified, currently authorized subscription is eligible for
`deliver`. The transport alone registers no public endpoint, tool, schedule or
subscription. It takes no GitHub, OAuth or worker credentials and never uses
the [private worker bridge](management-worker-private-network.md) to send a
callback.

## Endpoint checks

Provide an absolute HTTPS URI of up to 8,192 printable ASCII characters. Use
an ASCII DNS name with an explicit domain, or a public IPv4 or bracketed IPv6
literal. Encode international domains as IDNA and escape non-ASCII path and
query bytes. Credentials, fragments, ambiguous authorities, control characters
and scoped addresses are refused. The path and query can be sensitive.

Each verification or event attempt opens its own direct connection. All
returned IP addresses must be public unicast. Private, loopback, link-local,
multicast, reserved, shared, documentation and transition ranges cannot be
used. A mixed public and non-public answer fails before dialing. The transport
dials a numeric address from the checked result and checks the connected
address and port. TLS checks the original hostname and the certificate chain
against the system trust store. HTTP uses the original authority. There is no
second name lookup for the dial, proxy, automatic redirect, connection reuse
or ambient authorization header.

The transport uses a ten-second monotonic deadline. Resolution waits at most
three seconds, with at most 16 outstanding resolver threads and 64 answers per
lookup. A late resolver has no socket or send capability. Each TCP connect
waits at most three seconds within the total deadline. The caller can supply
a bounded `before_send` authority check after TLS. The transport requires
an explicit true result and checks the remaining deadline before writing.
Callers must bound their own synchronous work.

## Proof of endpoint possession

Supply a `whsec_` secret with canonical standard Base64 encoding of 24–64
bytes. The signed verification POST carries only `type` set to
`verification` and a fresh, single-use challenge from 32 random bytes. Each
request has its own random `webhook-id`. The receiver must return a 2xx
response with a JSON object containing the matching `challenge`. The sender
checks the echo in constant time within the original deadline. Duplicate
fields, replayed responses and invalid JSON fail. The entire verification
response is limited to 32 KiB on the wire, including headers and framing.
The decoded body is limited to 4 KiB.

A successful verification can be reused for 60 seconds in the same process
for the same authenticated owner, exact callback URL, subscription ID and
signing key. Rotation requires a new challenge. The cache stores at most
256 entries using digests and monotonic expiry. Omitting the authenticated
principal disables this cache. A hit does not supply authorization, delivery
state or a cached destination address.

A failed verification raises `CallbackEndpointError`. The MCP adapter can
return JSON-RPC code `-32015` and the bounded category in `data.reason`,
for example `challenge_failed`, `forbidden_destination`, `tls_failed` or
`timeout`. Expose only the category. Never log request arguments, callback
URLs, secrets, response content or exception locals.

## Event attempts

The publisher supplies one event and validates the subscribed event name and
application data. The transport requires a nonempty `eventId` and `name`,
a timezone-qualified ISO timestamp, `cursor` set to null and a `data` object.
The complete UTF-8 JSON body must fit in 262,144 bytes. The body is serialized
once, signed and sent as those exact bytes.

Both request types use `Content-Type: application/json` and
`X-MCP-Subscription-Id`. Standard Webhooks uses `webhook-id`, the signing
time in Unix seconds in `webhook-timestamp` and `webhook-signature` with
`v1,` followed by the Base64 HMAC-SHA256 of the ID, a period, the timestamp,
a period and the body. The Python standard library implements the guide's
signing algorithm. The locked `h11` library handles HTTP/1.1 framing.

For events the webhook ID is the event ID. Retries retain the event ID and
occurrence time and sign again at send time. During a rotation the caller
supplies `previous_secret` and its fixed Unix expiry `previous_until` together,
with at most 300 seconds of overlap. The signature header includes current
and previous signatures separated by a space until expiry. A single attempt
returns the HTTP status after bounded response headers and ignores the event
response body. Redirects fail. A 2xx acknowledges HTTP receipt only. The
delivery owner stops on 410 or 413 and controls eligible retries. Independent
client evidence is needed to show that ChatGPT or Dot acted.

## Verification

Run `bash scripts/test.sh --ci-tests-only tests/test_management_event_callback.py`.
The controlled TLS receiver uses its own HMAC implementation to verify bytes
received over the socket. Its local resolver and dial routing exist only in
tests. This transport adds no worker decision, dashboard trace, operation or
delivery queue. The tests establish the HTTPS exchange and its failure
boundaries without contacting an external subscriber.
