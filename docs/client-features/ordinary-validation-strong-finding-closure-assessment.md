# Ordinary validation strong-finding closure assessment

Ordinary adversarial validation accepts an optional controller-captured
`ReviewExecutionInput` for an accepted strong-review finding set. When supplied,
the normal ordinary prompt includes the complete accepted finding bundle,
Requirements and policy identities, audited and evaluated heads, cumulative
diff, repository evidence, round, revision, and ordinary attempt identity. The
reviewer returns the ordinary verdict and a separate `closure_assessment` in the
same semantic response; no extraction or closure-only model call is made.

The only required identity echo in a new nested assessment is the exact
[contract label](independent-strong-audit-and-ordinary-closure.md#contract-identity-in-the-reviewer-response).
The controller supplies all other identity fields, including round, attempt
and head, from the captured input
and rejects contradictory identities, missing or duplicate dispositions,
unknown finding IDs, missing evidence, or invalid scope. A complete assessment
retains the actual ordinary backend/model provenance and independently reports
each finding as `FIXED`, `INVALID`, `OPEN`, or `INCONCLUSIVE`, plus cumulative
scope as `BOUNDED`, `EXPANDED`, or `UNKNOWN`. Invalid or absent extension data is
recorded as a closure diagnostic without erasing a valid ordinary verdict.
The prompt reports finding convergence as PASS independently of scope: resolved
findings with EXPANDED/UNKNOWN scope still require a renewed Strong audit and
cannot authorize bounded closure or merge.
The retained result also carries repository and PR identity, audited head,
review-cycle open epoch, and ordinary attempt sequence. Missing required
identity or repository/diff evidence makes the optional context explicitly
unavailable, while duplicate closure JSON members or malformed extension fields
remain extension-only diagnostics and cannot erase valid ordinary findings.

The extension is deliberately non-authorizing. It does not accept durable
findings, complete a review cycle, resolve threads, publish a review, or merge a
PR. Follow-up semantic responses must contain their own complete assessment;
favorable evidence is never carried forward from an earlier response. Calls
without closure input preserve the existing ordinary-only prompt and result.

The ordinary invocation returns one JSON object with an outer `result` and a nested `closure_assessment` object using its own `result`. All closure identity, findings, dispositions and cumulative scope fields belong to that nested object. The embedded prompt declares this envelope and the exact ordinary requirement-ID manifest. Both review roles use `#<issue>/REQ-NNN` for explicit requirements. Unqualified or unknown coverage IDs remain invalid; no implicit alias translation is performed. Legacy extracted IDs retain their deterministic hash format. An obsolete `verdict` response cannot authorize closure.
