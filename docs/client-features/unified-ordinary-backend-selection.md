# Unified ordinary backend selection

Ordinary Issue implementation uses one repository-scoped `[backend]` policy
for local and remote backend aliases. `priority_groups` is an ordered array of
non-empty arrays; quota strategy ranks only members of the same group and can
never promote a later group. `order` is the shorthand in which every entry is
its own group. Repeated normalized aliases are considered only at their first
position, while separately named aliases remain separate candidates even when
they resolve to the same backend type.

An explicitly empty `order` or `priority_groups` is an empty pool and starts no
implementation. `default` is used only when neither selector is present, and
the built-in fallback is `codex` only when `default` is also absent. Disabled,
quota-ineligible, and invalid candidates are never replaced with an
unlisted default.

The old top-level `backend_cloud` key is a configuration error, including an
empty or disabled table and including a key inherited from the base file. This
is an immediate breaking cutover: files are neither rewritten nor merged into
the new policy. Move inline provider settings to a named declaration and then
place that alias in `[backend]`, for example:

```toml
[backend]
priority_groups = [["remote-a", "local-b"], ["remote-c"]]
default = "local-b" # fallback only when neither selector key is present

[backends.remote-a]
backend_type = "codex-cloud"
environment_id = "example-environment"

[backends.local-b]
backend_type = "codex"
```

Repository overrides recursively inherit unmentioned scalar and table values,
but replace arrays as a whole. Consequently, inheriting `backend.order` while
adding `backend.priority_groups` is invalid; the base policy must remove the
conflicting selector. Dedicated high-score, no-edit, and adversarial-validation
policies remain independent of this ordinary pool.

The `create-feature-issues` and `fix-to-pass-tests` commands consider the
ordinary priority groups in configured order when building their synchronous
backend lists. These lists omit OpenSandbox and task-only providers such as
Codex Cloud and Claude Routine, including aliases that resolve to those providers.

When no dedicated no-edit policy is present, synchronous message generation
inherits only synchronous-capable aliases from the ordinary pool. Filtering
task-only cloud aliases preserves the order of the remaining candidates.
An all-cloud inherited pool reports that no synchronous backend is available.

At startup, `process-issues` and `serve` with an OpenSandbox or task-only
candidate check the first candidate's required capabilities. The general LLM
manager uses the synchronous candidates in configured order for ad hoc prompts,
including the default difficult-Issue fallback. The message/no-edit manager
uses its own policy. When all selected aliases support synchronous execution,
`serve` checks every selected alias and requires both prompt managers to
initialize. A default outside the selected pool does not participate in startup.

The ordinary Issue dispatcher re-reads the full pool from configuration for
each Issue and sends task-only remote candidates to their asynchronous
adapters. When projected startup finds no synchronous candidate, it leaves the
general manager uninitialized and can still initialize a dedicated synchronous
no-edit manager. With an empty ordinary pool, `serve` skips ordinary backend
startup checks and starts the retained work runner. An admitted job continues
under its recorded provider and route. Fresh ordinary implementation remains
deferred, including a difficult Issue that lacks a dedicated backend and has
no synchronous ordinary fallback.

An explicit `process-issues --review-without-merge` PR also accepts an empty
ordinary pool. It initializes the configured no-edit projection and leaves
retained correction selection to the ordinary PR ownership and publication
checks. Other `process-issues` invocations still require a nonempty pool unless
they use the existing resume path.

Projected startup rebinds both process-lifetime prompt managers to the
effective configuration with `force_reinitialize=True`. It clears the
corresponding singleton if a projection is empty. Later calls to
`get_llm_backend_manager()` or `get_noedit_backend_manager()` in that state
raise instead of using an earlier repository's settings.

Building either manager also eagerly constructs its selected candidate's
client (for example an `OpenCodeClient`, which probes its CLI executable at
construction time). Since neither manager is on the path to ordinary
dispatch, `process-issues` startup isolates that construction failure: it
logs a warning, leaves the corresponding singleton uninitialized (clearing
any stale one), and continues. An earlier ordinary candidate that the
policy would actually select (for example Codex Cloud, first in the pool) is
therefore never blocked merely because a later, unused local fallback's own
prerequisites (missing executable, model, or similar) are not met.

`codex-opensandbox` participates in the configured pool as a durable Issue
job backend. Its alias and provider are recorded with the common local-job
handoff. Synchronous managers omit it from their candidate projection. The
[OpenSandbox setup](opensandbox-issue-implementation.md) covers broker
provisioning, difficult Issues and continuation of a retained publication.

For a queued local Issue, the runner checks the factory's configured provider
against the admitted provider before recording entry. The client is constructed
after that checkpoint. On a provider mismatch, the original job remains pending
and can run once the alias resolves to the admitted provider again. A queued
local conflict repair stays pending if its alias is reassigned to OpenSandbox.
Its local editor can run once the alias is restored.
