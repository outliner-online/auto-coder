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
