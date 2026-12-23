# Jules retirement from ordinary Issue dispatch

Ordinary Issue backend selection no longer recognizes `jules` as a backend type.
A selector that names a retired Jules alias fails configuration resolution before
dispatch; it is not filtered into an empty pool and does not silently acquire a
default. Valid selectors retain the configured order and priority-group boundaries
of supported local, Codex Cloud, and Claude Routine candidates.

The ordinary adapter also rejects a directly supplied retired provider candidate
before any provider effect is called. The difficult route ranks only the configured
`backend_with_high_score_cloud` candidates. It uses the same Issue adapters
as ordinary dispatch. Synchronous candidates need a supervised job and
execution owner. Unsupported or retired entries cannot launch work.
A configured pool that runs out of candidates defers. Only an absent
selector can reach the existing fallback after contract and destination checks.

Cloud startup follows the enabled ordinary selector, including aliases for
remote tasks and synchronous `codex-exec-cloud`. Backends present only in
the difficult pool do not enable ordinary Cloud mode. Each registered
factory declares local, hosted synchronous or remote task execution.
Both hosted modes enable Cloud, while only remote tasks are excluded
from synchronous managers. The legacy
`--jules-mode`/`--no-jules-mode` CLI selector is no longer available.
Retired speculative parallelism settings do not participate in supported
startup configuration.

This change is observability-neutral for supported dispatches: existing selection
and provider handoff events retain their stages and fields. Unsupported provider
candidates cannot reach the provider selection effect, so no new dashboard event
schema or production-to-view scenario is introduced.
