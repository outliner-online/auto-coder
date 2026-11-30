# Ordinary cloud-owned conflict handoff

Ordinary mergeability remediation resolves an existing Codex Cloud or Claude
Routine owner before preparing a legacy checkout. It then uses the uncached
GitHub pull-request reader to require the same repository, PR, head ref/SHA and
base ref/SHA to remain open, unmerged, and affirmatively conflicting before it
enters the shared typed cloud-conflict dispatcher.

The resolved provider type, configured transport client, and task identity are
carried through dispatch, so named Claude Routine backends do not depend on a
backend-name prefix. Cloud delivery reservations bind both the base ref and SHA;
an accepted receipt for another ref cannot satisfy a retargeted conflict even
when the commits are identical. A transport result that may represent a started
Claude send remains pending because that provider has no authoritative receipt
reader, while a conclusive pre-send quota hold releases the new reservation for
normal retry after its deadline.

Changed or incomplete target evidence, unknown mergeability, and non-conflicting
states defer without cloud delivery or local checkout. Local, dependency-bot,
Jules, unsupported-owner, quota, receipt, and merge gates keep their existing
paths. The change is observability-neutral: it reuses the existing remediation
and typed repair outcomes and introduces no new trace event or dashboard schema.

Focused production-origin coverage is maintained in
`tests/test_pr_mergeability_remediation.py` and durable delivery coverage in
`tests/test_cloud_conflict_delegation.py`.
