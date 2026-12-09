# Legacy ordinary review-context parent absence reuse

This behavior applies to the legacy Release code based on
`a427eff3e7d1ee3617ae35abd4d6332816514628`. It does not restore legacy Issue
requirements to the managed-specification resolver on main.

## Production origin and freshness boundary

The ordinary reviewer calls `run_adversarial_validation`, then
`build_adversarial_validation_context`. The builder resolves linked Issues with
`resolve_issue_oracles`, using the existing strict Issue retrieval, and passes
that resolution to `get_linked_issues_context`. Ordinary rendering previously
called the best-effort `get_parent_issue_details` for each verified child. An
uncacheable native parent 404 therefore caused another parent GET on every
build, even when the successful child response remained HTTP-fresh. Other
ordinary prompt builders also call this renderer directly. This is a reachable
eligible source of repeated reads; aggregate production endpoint counts do not
establish how many recorded requests came from this caller.

Deferred input comparison (`_deferred_validation_inputs_current`) calls the
builder with both `bypass_cache=True` and `strict_issue_context=True`. Snapshot
reconfirmation (`validation_snapshot_is_current` and other forced builder calls)
uses `bypass_cache=True` even when strict parent completeness is not requested.
The builder now forwards that existing force flag to the renderer. Neither path
consumes ordinary absence reuse. Their readers, HTTP freshness, error handling,
legacy requirements and authority to act remain unchanged. Dispatch's composite
hierarchy check continues to use its existing strict readers.

## Bounded ordinary observation

Only ordinary standalone review context can retain one process-local absence
observation per client for 30 seconds. It requires a successful child read whose
revision matches the resolver's verified Issue and a native parent 404 under one
pinned credential. Repository, Issue, revision, credential/authority and the
existing hierarchy-read generation bind the observation. Native 404s need no
freshness header or ETag; no HTTP-wide negative TTL or persistent evidence is
introduced. Unknown revisions retain the old reader. Errors, throttling, absent
or unverifiable children and malformed responses cannot establish absence.

Expiry, binding changes, existing Issue-read invalidation and general/strict
parent reads discard reuse. A local epoch fences older in-flight absence writes
when fresh parent reads run or a context read observes an attached parent. The
older operation retains its own observed result without publishing that result
as reusable absence after newer evidence. Reuse adds no wire lookup and does not
extend the original expiry.
Establishing or renewing an absence lease requires a native parent observation.
The helper first uses normal HTTP freshness, including cacheable positive parent
responses. The existing cache boundary's actual `GitHubRequestOutcome.provenance`
is carried on the returned response as an operation-local extension. Only a 404
with `LOCAL_CACHE` provenance triggers one `Cache-Control: no-cache` refresh.
A first response already marked `NETWORK` is not fetched again. Missing or still
cached provenance after that refresh cannot establish absence. A warm qualified
lease still skips the parent lookup; general parent readers and strict dispatch
keep their existing HTTP freshness policy. No additional cache, persistent state
or time heuristic is introduced.

Declared `Parent-Issue` metadata stays on the existing legacy reader, including
its existing promotion attempt and fallback context. This optimization neither
adds nor authorizes hierarchy mutations. Existing parent-body rendering and
best-effort versus strict failure behavior are preserved.
If the paired child read has a different revision from the resolver's verified
Issue, no absence is cached. The operation delegates to the existing legacy
reader before reading the native parent through the optimization. This preserves
fallback context when the newly observed child declares `Parent-Issue` while the
native parent endpoint still returns 404, with the same existing promotion
attempts and no added writer.

## Offline verification and main decision

`tests/test_legacy_review_parent_reuse.py` calls the real review-context builder,
resolver, GhApi adapter, HTTP cache and captured transport with an isolated HOME
and fake repository-bound credentials. It never supplies an Issue oracle.
Three identical ordinary contexts send three parent GETs through the original
reader and one through bounded reuse. Including the PR diff/count and verified
child, total wire GETs fall from six to four. Rendered context and the existing
Issue Requirement manifest remain identical. Forced strict/non-strict validation,
dispatch, expiry/invalidation, denied/unbound reads, authority changes, legacy
fallback and synchronized newer-parent observations have separate regressions.
The captured mid-build revision-change regression compares complete context and
promotion counts with the original reader, without injecting an Issue oracle.
Cacheable-404 controls retain the lease through +29 seconds, then expire it at
+31 seconds or explicitly invalidate it. Each refresh sends exactly one new
native parent GET and either renders the late parent or establishes a new
absence lease from the new wire response.
The cache boundary's recorded provenance distinguishes that cached 404 from its
single native refresh. For an existing native parent with HTTP-fresh 200
responses, three builds send one parent GET through both the original reader
and this helper (seven total wire requests each), with identical rendered
context and no absence lease.

Main's managed adopted-or-empty resolver has no corresponding legacy Issue
producer. The main candidate is intentionally unchanged. Its disposition needs
a separate owner decision; these legacy regressions do not establish main
reachability or authorize a change to main's requirement contract.

This is observability-neutral for processing origins, admission decisions,
provider routing, outcomes, durable resumption and structured event schemas.
Wire diagnostics continue to describe actual transport sends, now using the
existing controller Issue-read adapter for the paired ordinary observation;
local absence reuse invents no wire response. Dashboard processing/view contracts
are unchanged.
