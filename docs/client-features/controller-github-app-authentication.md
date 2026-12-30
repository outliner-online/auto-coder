# Controller GitHub App authentication

Controller authentication is selected per repository with `select_controller_auth`. When no
`github-app-auto-coder-controller` table is present, an explicitly supplied token retains
precedence over the existing `GITHUB_TOKEN`, `gh auth token`, and GitHub CLI configuration
discovery. A present table always selects App mode; invalid configuration or GitHub evidence
fails closed and never falls back to another credential role.

The global `~/.auto-coder/config.toml` is deep-merged with
`~/.auto-coder/<owner>/<repo>/config.toml`:

```toml
[github-app-auto-coder-controller]
app_id = 12345
private_key_path = "~/.auto-coder/auto-coder-controller.pem"
```

`app_id` must be a positive integer. The optional key path must be absolute or start with
`~/`; its default is shown above. Installing the App, storing its PEM, granting it access to
the repository, and approving the required repository permissions are deployment
prerequisites and are not performed by Auto-Coder.

Consumers retain the selected provider and call `credential_for(repository, permissions)`
immediately before each outbound request. App credentials are renewed when no more than 60
seconds remain. `invalidate` affects only the exact returned snapshot, so it cannot discard a
newer concurrent credential and never replays a consumer operation. Authentication failures
contain only a nonsecret stage and category.

Each retained provider caches credentials separately for the exact normalized permission
tuple. Alternating Actions, Checks, Issue or PR scopes reuses their independently verified
snapshots; it never substitutes a superset credential. Expiry and snapshot invalidation
apply independently to each scope. Creating another provider still creates a separate
memory cache; no process-global credential sharing or broader-credential fallback is added.

During one specification progression pass, registered planning PR observation
and submitted-family repository verification reuse the destination's read
provider. Each selection rereads the effective global and repository App
configuration and checks the configured key's file identity and revision.
Changing either starts a fresh provider. Read failures discard the retained
selection without replay. A local governor deferral retains the selection and
its original retry deadline. The next pass starts with fresh selections.
Personal credential selection, merge sender credential acquisition and App bot
account proof follow their existing paths.

The counted production-path replay in
`tests/test_specification_progression_requests.py` reaches the ordinary
exact-head merge and correlated adoption. Both runs read fresh merge policy
with Contents write and use that same credential for the merge PUT. Metadata
read exposes repository identity without merge flags in the fixture. In one
ready-candidate pass, `GET /app`, the repository installation lookup and the
installation-token POST each decreased from 27 to 10. The other 72 requests
matched, including strict PR state, reviews, checks, repository metadata and
policy. The unknown-policy, disabled-policy and late-head-change cases defer
before sending a merge. Credential reuse keeps the existing request pacing,
registered-role trace events and dashboard projection.

Ordinary `resolveReviewThread` alone requests `pull_requests: write` and
`contents: write` for the bound repository, matching the compatibility evidence in
[github/gh-aw#35726](https://github.com/github/gh-aw/issues/35726). PR reads,
comment writes, review publication and unresolve (including stale rollback) retain
their existing scopes. This does not change App configuration or installation
grants. If the existing installation cannot issue the exact credential, no resolve
is sent under another credential. The existing closure error identifies both
required capabilities and the sanitized authentication stage/category; an
unavailable credential is not classified as a definitive mutation refusal.
Current-head and discussion checks, exact-thread mutation confirmation, native
closure reconciliation and the unresolved-thread merge gate still apply.
`test_ordinary_closure_requests_exact_resolver_scope` in
`tests/test_review_thread_closure_receipt.py` exercises ordinary closure through
the real App provider with controlled issuance and mutation boundaries, including
rejected issuance and insufficient returned permissions. These fixtures establish
the request contract, not the grants of any deployed installation.
Ordinary exact-head PR merges request only `contents:write` from the
repository-bound Controller provider for the REST merge mutation. PR observation
and delivery reconciliation retain `pull_requests:read`; required approval uses
the distinct Reviewer App's `pull_requests:write` credential. An unavailable
Contents write grant prevents the merge send and cannot settle the PR or linked
Issues. This uses an existing installation grant, without changing installation
permissions, branch protections, or historical authorization/refusal records.
The repository-owned merge scheduler resumes normal PR processing through the
same `_merge_pr` entry and adapter; it has no separate mutation credential path.
Run `bash scripts/test.sh tests/test_controller_merge_permissions.py` for local
synthetic issuer and HTTP coverage of exact repository/permission selection,
actual adapter sends, correlated receipts, missing grants, retained forbidden
blocks, separate approval, and read-only uncertain-delivery reconciliation.

Authentication clients resolve the current process-wide request boundary at each wire
attempt, including clients selected before the engine installs its governor. The admitting
boundary also receives that attempt's response or failure even if configuration changes
while it is in flight. During cooldown, warm scopes require no authentication HTTP, and
cold scopes cannot send App verification, installation lookup or mint requests past the
governor. Cold and expired scopes preserve the same typed, definitely-not-sent local
deferral, reason and retry deadline as warm scopes. The CI status caller propagates
credential-checkout deferral before observing CI or starting any operation; it does not
report a credential rejection. Genuine HTTP, transport and malformed authentication
failures retain their sanitized error contract. Pending checkout never selects an
alternate scope, falls back to another credential or replays a consumer operation.
Bot account identity still requires the canonical numeric account lookup after a fresh
App identity verification; cached tokens do not manufacture identity evidence.

The provider verifies App identity, installation, permissions, expiry, and an exact singleton
repository grant before publishing a credential. Its stable authority key contains no token.
App identity is obtained with the App JWT; personal identity uses authenticated `GET /user`.
Credentials and identity evidence are memory-only and are reconstructed after restart.

Operational App identity also requires a canonical `GET /users/{bot-login}` lookup
with the selected repository installation credential. The exact bot login derived
from the verified App slug must match, and the account ID must be a positive integer
distinct from the App ID. This proof uses the same binding rule as corrective Git
identity. Missing, malformed, mismatched or unavailable account evidence fails closed
before stale-thread, closure-receipt or feedback recovery can act. It neither
substitutes the App ID nor grants authority from a matching login alone. Pending
receipts remain available for recovery with the original reply after proof succeeds.

`create_controller_client(repository)` composes that provider with the shared management
adapter. Injected Issue and PR management callers use `GitHubClient.api_for`, which resolves a
credential at every wire send (including later pages on a retained GhApi object) rather than
copying an installation token into the process environment. The legacy singleton remains the
startup default for consumers without an injected repository-scoped client; Git, native
reviewer-App publication, provider APIs and human-operator actions remain separate credential roles.

Controller-App PRs keep the local implementation marker and ordinary review/repair route. A
`[bot]` suffix does not turn such a PR into a dependency update. Deployments with restrictive
Issue/PR author allowlists must add the App's bot **account ID** (the identity observed on the
created PR), not the GitHub App ID. Recording-transport fixtures demonstrate routing and token
renewal only; they do not prove that a live installation has deployment permissions.

This adapter change is observability-neutral: it retains the shared request outcome boundary
and existing trace event schema, while changing only authorization selection immediately before
the request is sent. Dashboard event names, outcomes, and fields are therefore unchanged.
The ordinary resolver scope correction is also observability-neutral: it retains
the same provider, transport and closure consumer. Credential checkout failures
still populate the existing `resolve-confirmation` unfinished reason, while an
inexact mutation confirmation still leaves closure pending; no admission,
resumption or dashboard projection changes are introduced.
Account proof failure retains the existing `pr.review-thread-gate` failure with
`phase=stale-rollback-registry`; successful proof permits only the existing recovery
and subsequent checks, without granting merge authority. Synthetic provider-to-handler
regressions are `test_app_provider_no_blockers_crosses_real_pr_recovery_gate` and
`test_app_provider_rejected_proof_retains_receipt_then_recovers_same_reply` in
`tests/test_review_thread_closure_receipt.py`.
