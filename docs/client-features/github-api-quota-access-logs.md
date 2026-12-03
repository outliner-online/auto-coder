# GitHub API quota access logs

Normal Auto-Coder logger initialization enables a dedicated JSON Lines access log
for GitHub requests observed by the existing Python HTTP boundary. Loguru writes
these events to standard output and to daily files under
`~/.auto-coder/logs/github-api/`, independently of the ordinary application log
level. Each process has its own file suffix; instances can share the directory
without sharing an open file or rotating each other's active stream. The process
run ID survives logger reconfiguration, so an in-flight attempt stays correlated.
API events use stdout by default. Commands that explicitly select another
logging stream retain that routing, keeping pipeable data output clean while
dedicated file logging continues.

`AUTO_CODER_GITHUB_API_LOG_DIR` overrides the directory. Otherwise
`AUTO_CODER_HEALTH_LOG_DIR` supplies its parent, when configured.
`AUTO_CODER_INSTANCE_NAME` labels the instance; the existing `AUTO_CODER_CHANNEL`
is the fallback, followed by `default`. The label, process ID and random process
run ID accompany every record. `AUTO_CODER_GITHUB_API_LOG_ENABLED=0` disables the
feature. `LLM_LOGGING_DISABLED` suppresses file output while retaining stdout.
Tests do not enable persistent access logging unless they opt in explicitly.

## Quota attribution

Quota identity is observational metadata, never an admission or authentication
rule. The controller and reviewer register their already available App IDs and
installation IDs when producing credentials. The transport resolves the actual
Authorization value after authority guards have finished rebinding it. A bounded,
thread-safe, memory-only registry retains credential fingerprints internally;
neither credentials nor fingerprints are exported to logs.

The keys are `app_installation:<app_id>:<installation_id>`, `app_jwt:<app_id>` and
`user:<account_id>`. Installation keys survive token refresh, repository selection
and permission changes. Existing successful authenticated `GET /user` responses
supply user attribution without an additional request. Different known tokens
for the same user share a user key. Roles such as `controller` and `reviewer`
remain distinct metadata even when they share a quota owner.

Unresolved credentials receive an opaque, process-local `unknown:<random>` key
and `attribution=unknown`. This includes externally supplied installation or
Actions tokens whose ownership was not established by an existing provider.
They are not guessed to be personal tokens from their environment-variable name
or prefix. Requests without credentials are labelled `unauthenticated`; the
outbound IP is not resolved, so that label does not prove a shared cross-host
quota. Registry eviction may return an unresolved label until the provider
registers its cached credential again or another existing identity response
arrives. Earlier unresolved events are not retroactively assigned to a user.

Group known primary quotas by API origin, quota key and GitHub's
`X-RateLimit-Resource` (`core`, `graphql`, `search`, etc.). App JWT labels identify
App-authenticated traffic; they do not assert that all such endpoints have a
single published allowance. GitHub determines actual limits from authentication,
resource and deployment; the logger records response values rather than fixing
an assumed limit. See [GitHub REST rate limits](https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api).

## Wire evidence and counting

`wire_start` is emitted immediately before an admitted transport attempt.
`wire_response` captures that attempt's raw HTTP status and response quota headers
before body processing, redirects or cache reconstruction. A transport failure or
cancellation instead emits `wire_failure`; delivery may remain uncertain.
A process crash can leave a start without a terminal event. The same attempt ID
joins these events; counting both start and response would double-count requests.

`wire_detail` optionally refines the same attempt with a body-derived throttle
classification or verified user identity. It is not another send and never
replaces raw HTTP status or quota headers. This preserves GraphQL rate limiting
reported in an HTTP 200 body. Each same-origin redirect hop has its own attempt;
foreign artifact download URLs and their quota-looking headers are excluded.

Local cache hits are `local_cache_hit`, have no fresh quota metadata and are not
network attempts. Conditional revalidation is a real send and retains HTTP 304
even when Hishel returns a reconstructed 200 to its caller. Admission refusals
produce no wire start. Retries have separate attempt IDs. Request counts and
primary quota units are different quantities; cumulative `used` header snapshots
must not be summed, and a missing header is not zero.

Records include UTC timestamps, request/attempt identity, caller location,
subsystem, method, path without query parameters, repository/item when available,
authentication attribution, status, response-header latency, rate-limit headers,
Retry-After, GitHub request ID and delivery/classification. The nearest application
caller is recorded without argument values. GraphQL uses its operation name or a
short document digest, never its document or variables. Request/response bodies,
Authorization/Cookie headers, arbitrary exception text and successful payloads
are not included. The header latency and start/terminal timestamps are useful
for burst diagnosis; they are not measurements of GitHub's internal CPU usage.

Logging and attribution failures never authorize, refuse, retry or change the
result of an API operation. The governor's durable state, observation callbacks,
cache behavior and credential selection remain authoritative and unchanged.
These logs cover the instrumented Python boundary, not independent provider CLIs,
external GitHub Apps or arbitrary `gh` executions. No periodic `/rate_limit`
requests, interception proxy or new database is added.

## Retention

Files are named
`requests-YYYY-MM-DD-<instance>-<pid>-<run-id>.jsonl`. Previous days from an active
writer are gzip-compressed. Cleanup runs on startup, day change and an hourly
background task, including periods with no API traffic. It removes only this
managed file family, including expired compressed files and interrupted
compression temporaries, across inactive process suffixes.

Retention is seven complete UTC days plus the current partial day: approximately
one week, at most eight days plus the hourly cleanup interval. Daily granularity
avoids rewriting a live day's file. Writers open and close each append so an idle
writer cannot pin an expired descriptor. If all Auto-Coder processes are stopped,
cleanup resumes at the next startup; no external scheduler is installed.
The ordinary 14-day application file excludes GitHub request diagnostics and
access events, so new accesses are not duplicated into a longer-lived file.
Existing pre-upgrade application archives are not rewritten by this feature.
An external collector of stdout, including Docker logging, has its own retention
policy and must be configured separately if it retains that output.

## Offline inspection

Run the maintained script from a source checkout; it performs no API calls:

```bash
python scripts/summarize_github_api_logs.py ~/.auto-coder/logs/github-api
python scripts/summarize_github_api_logs.py ~/.auto-coder/logs/github-api --group-by instance --group-by endpoint
python scripts/summarize_github_api_logs.py ~/.auto-coder/logs/github-api --json
```

It reads JSONL/gzip files, counts each run/attempt once, applies detail enrichment,
and reports responses, transport failures, incomplete attempts, classifications,
status counts, minimum remaining quota and the latest available snapshot.
Malformed/truncated records and unreadable files are reported; partial evidence
is not silently presented as a complete account of all GitHub traffic. Optional
`instance`, `endpoint` and `subsystem` dimensions help locate high-volume callers.

Regression coverage uses the production provider, transport, Hishel cache and
Loguru paths. It includes a real local HTTP server round trip to stdout/file,
raw 304 revalidation, redirects, credential rebinding, GraphQL throttles,
received-header body failures, logging failures, idle expiry, subprocess writers
and offline aggregation. Run the bounded files `tests/test_github_api_*.py` and
`tests/test_github_quota_identity.py` through `bash scripts/test.sh --ci-tests-only`.

This feature does not alter dashboard trace producers, lifecycle outcomes or
consumer schemas. Its independent diagnostic schema is consumed only by the
access-log summary script; existing governor and dashboard observations keep
their behavior. No dashboard view or graph change is required.
