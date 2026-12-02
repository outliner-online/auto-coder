# Jules retirement from ordinary Issue dispatch

Ordinary Issue backend selection no longer recognizes `jules` as a backend type.
A selector that names a retired Jules alias fails configuration resolution before
dispatch; it is not filtered into an empty pool and does not silently acquire a
default. Valid selectors retain the configured order and priority-group boundaries
of supported local, Codex Cloud, and Claude Routine candidates.

The ordinary adapter also rejects a directly supplied retired provider candidate
before any provider effect is called. The difficult/high-score cloud route admits
only Codex Cloud and Claude Routine candidates.

Cloud startup is derived from the supported remote providers in the effective
ordinary selector, not from Jules configuration. The legacy
`--jules-mode`/`--no-jules-mode` CLI selector is no longer available.
Retired speculative parallelism settings do not participate in supported
startup configuration.

This change is observability-neutral for supported dispatches: existing selection
and provider handoff events retain their stages and fields. Unsupported provider
candidates cannot reach the provider selection effect, so no new dashboard event
schema or production-to-view scenario is introduced.
