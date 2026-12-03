# Correct Issue implementation guidance through management MCP

This opt-in feature lets a specification reviewer delegate a **standalone Issue's non-normative implementation guidance** to a separate Auto-Coder model invocation. It does not use the ordinary code implementation queue or reserve an implementation slot. The writer never approves a review, manages labels, creates Issues, or changes requirements, acceptance criteria, dependencies, titles, or files. Only the contents of the single English `## Initial Implementation Prompt` section are eligible. Review the final GitHub body independently before handing it to implementation.

An operator must explicitly configure `AUTO_CODER_ENABLE_MCP_ISSUE_GUIDANCE_CORRECTION=1` on the private worker. It is off by default. The existing authenticated Management MCP and signed Supervisor-to-worker bridge are required; the public diagnostic API has no write route. Existing management target policy applies, including no writes in observe mode, and the existing Controller credential must be authorized to write Issues in that repository. Do not broaden a credential's grants as part of the workflow.

1. Fetch the exact open, standalone GitHub Issue and confirm it is `review-ready` (not `implementation-ready`). Hash the UTF-8 body without normalization. Call `auto_coder_request_issue_guidance_correction` with its target, number, body SHA-256, bounded findings, and a stable idempotency key.
2. Poll `auto_coder_issue_guidance_correction_get` with the receipt ID. `QUEUED` and `GENERATING` are not done. `PROPOSED` supplies a digest for the exact worker-generated replacement. This phase has no GitHub PATCH.
3. The requesting reviewer calls `auto_coder_publish_issue_guidance_correction` with the proposal's digest. This can be part of a normal automatic client loop; no separate manual click is inherent in the tool. Publish rechecks the authenticated caller, live target policy, current worker incarnation, and a short publishing deadline. The worker checks for new GitHub edits, state or eligibility changes immediately before the body-only PATCH. GitHub does not provide an atomic compare-and-set for Issue edits, so an external edit in the narrow interval between this final GET and PATCH cannot be ruled out. No external edits are locked by this feature.
4. Only `SAVED` with a verified GitHub body hash is publication. Read the saved Issue back and perform a fresh independent re-review. A proposal, connection receipt, successful model call, or attempted PATCH is not completion.

Identical submission keys are scoped to the same principal, MCP client and fixed worker target. Conflicting requests, stale snapshots, mismatched digests, and unscoped status reads are rejected. If the PATCH may have been sent but cannot be verified, the worker reports `UNKNOWN` and will not issue a second PATCH or accept a competing write for that Issue. Read GitHub and reconcile before any manual correction. Neither the model response nor the incoming Markdown is executed as code. The worker uses a fresh configured read-only Issue-model invocation, not the review's conversation or a resumed coding session.

An explicitly authorized [Release maintenance worker](release-maintenance-startup.md)
can serve one pinned correction while all normal automation is suspended. Only
the guidance request/publish readiness check accepts its distinct maintenance
READY observation; ordinary reevaluation still requires daemon-serving readiness.
The operation ID, Issue/body version, findings digest and authorization expiry
must match the local operator grant, in addition to the existing authenticated
principal, target, worker and publication checks. No legacy queue is polled.

## Dedicated generation backend

Select the generator independently of Issue/PR review, implementation,
`backend_for_noedit`, and arbitrary verification execution:

```toml
[backend_issue_guidance_correction]
backend = "codex"
```

The section accepts exactly one nonempty `backend` string referencing an enabled
configured local `codex`, `claude`, `muse`, or `opencode` adapter (including aliases
with that exact `backend_type`). Cloud, MCP, unknown and disabled adapters are
refused. Built-in names cannot be remapped to a different adapter. Empty or
malformed sections fail configuration loading. Explicit selection creates one
fresh manager with no-edit options, no automatic session resume, and Codex final
message capture. It does not quota-rank alternatives. Multiple metadata providers
are refused; a missing CLI, unavailable provider, authentication failure or invalid
output fails generation without a proposal or Issue PATCH, never falls back to a
review/implementation backend, and never reopens automation. The existing no-edit
execution boundary and provider authentication contract still apply.

Omitting the entire section preserves the historical Issue adversarial-review
route, including its existing fallback policy. There is no automatic default
transition to Codex for existing installations: opt in by adding the section.
Removing it restores that historical route. Ordinary review, implementation and
verification selectors are unaffected.

Configuration uses the normal base path precedence (`AUTO_CODER_CONFIG_PATH`,
then `AUTO_CODER_LLM_CONFIG_PATH`, local `.auto-coder/llm_config.toml`, then
`~/.auto-coder/llm_config.toml`) and merges
`~/.auto-coder/<owner>/<repo>/llm_config.toml` for the authenticated worker's fixed
repository. This context also applies in Release maintenance, which does not
initialize the normal daemon's configuration context.

For `compose.channels.yml` Release with repository `outliner-online/auto-coder`,
the supported repository override is
`/runtime/home/.auto-coder/outliner-online/auto-coder/llm_config.toml` inside the
worker (`./runtime/release/home/.auto-coder/outliner-online/auto-coder/llm_config.toml`
on the Compose host). Add the section above there. The effective Release file is
operator-managed volume data, not a tracked deployment model configuration; the
repository example specifies Codex but does not activate a live worker.

Before controlled activation, install the changed source into an independently
verified runtime, ensure the selected Codex CLI is available to the worker UID,
and provision authentication through the existing Codex/provider contract.
Do not print, extract, or copy credentials. Existing Controller Issue permissions,
MCP grants/target policy, signed bridge, explicit guidance opt-in and (for
maintenance) current pinned operator authorization remain prerequisites.
Maintenance READY is not proof of provider availability. No live invocation or
activation is performed by editing this configuration example.

Run `bash scripts/test.sh --ci-tests-only tests/test_issue_guidance_backend.py
tests/test_issue_guidance_correction.py tests/test_release_maintenance.py
tests/test_management_runtime_mcp.py` for configuration/adapter doubles through
the real private routes and unchanged authenticated management boundaries.
