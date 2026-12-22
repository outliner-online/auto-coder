# Bounded Correction Contract Preservation

Bounded correction contract preservation guarantees that the exact correction scope,
authoritative requirements, and production-boundary regression oracles established
during adversarial review are carried immutably across repair handoffs and incremental
rereviews (GitHub Issue #2139, Stage S5 of the convergent PR review tracking family #2134).
It replaces unstructured concatenations of historical review comments with structured,
hash-identified repair bundles constructed from the PR-scoped Canonical PR Blocker Ledger.

## Canonical Blocker Snapshot as Sole Repair & Rereview Input

Repair and rereview inputs are built strictly from the canonical blocker snapshot in the
Canonical PR Blocker Ledger:
- **Controller-Owned Blocker Identity:** Every included blocker retains its persistent
  identifier (e.g. `blk_<hex>`), decoupled from comment and thread IDs.
- **Qualified Requirement References & Authoritative Text:** Each blocker explicitly cites
  its qualified Issue requirement (`Issue #<num>`, `REQ-<id>`) and authoritative requirement
  text from the validated manifest.
- **Accepted Original Correction Scope & Concern IDs:** The immutable scope description and
  constituent concern IDs accepted at initial admission are preserved across all iterations.
- **Production-Boundary Oracle Information:** Retains the authoritative boundary, required
  observable outcome, and regression oracle (evidence needed and minimal plausible incorrect
  counterexample).
- **Head & Manifest Binding:** Every blocker records the reviewed head SHA and requirement
  manifest revision bound to its current evidence.

## Verbatim Objective Preservation & Sole Implementation Contract

- **Objective Preservation:** The contributing Issue's short Objective is preserved verbatim
  as specification-scope evidence. It is never edited, replaced, or expanded into implementation
  obligations.
- **Requirements as Sole Contract:** The explicit `## Requirements` manifest is the sole
  merge-blocking implementation contract.
- **Non-Authoritative Context Separation:** Examples, suggested techniques, historical review
  comments, and implementation-agent claims are segregated into an explicitly non-authoritative
  context section. They illustrate ideas but cannot create unstated obligations or replace
  explicit requirements.
- **No Scope Enlargement or Symptom Masking:** Neither the controller nor the model may enlarge
  the correction to unrelated subsystem redesigns or silently replace it with a weaker,
  symptom-only workaround.

## Stable Bundle Identity & Explicit Supersession

Every repair handoff is bound to a deterministic, collision-resistant bundle identity
(`bundle_id`, e.g. `bnd_<hex>`):
- **Immutable Binding:** The bundle identity hashes the target repository, PR number,
  head/base branches, reviewed head commit, requirement-manifest revision, sorted canonical
  blocker IDs and accepted scopes, outcomes, and unmet status.
- **Durable Retention:** Bundles are durably recorded in the ledger database, enabling
  subsequent comparison and historical inspection.
- **Explicit Supersession:** When authority or scope changes (such as head SHA advancement,
  manifest revision changes, or accepted contract rebinding), the existing bundle is
  superseded by a new bundle that explicitly records `supersedes_bundle_id`.
- **Fail-Closed Staleness Fencing:** Senders attempting to deliver a stale or superseded
  bundle receive an explicit refusal/deferral. The system never silently mutates a bundle
  under an existing ID or falls back to an unvalidated raw review report.

For an accepted Strong finding on a managed PR, the local correction job
(including `codex-exec-cloud`) uses the same manifest revision as ordinary
repair. It derives that revision from the adopted specification identity and
ordered qualified Requirements. The Strong round's contract identity binds the
review, and the adoption ID remains part of local job ownership. Before offering
the job, the controller checks the current adoption, PR head and base, accepted
round and canonical blocker revision. It reuses the native PR response from
adoption verification and the revalidated route without another metadata read.
Recovered synchronous routes must also supply a matching base branch and commit.
Missing or changed evidence defers the correction without sending raw feedback.
When Strong publication succeeds in the same pass, only the transition from
pending to acknowledged may differ from the captured round. The controller
rechecks the acknowledged round before handing off the correction. Existing job
and retry identities stay unchanged. For ordinary external feedback, an
unavailable canonical scope stops local repair before contract resolution.

## Unmet Correction Communication & Defect Warning

When a corrective generation fails to resolve an open blocker:
- **Unmet Concerns Identified:** The next handoff explicitly communicates which constituent
  concern IDs remain unmet.
- **Observable Failure Rationale:** Explains why the submitted changes failed to establish
  the required observable outcome.
- **Defect Warning:** Rejects claims that a commit, pass body, renamed test, green helper
  test, source-text assertion, or documentation assertion proves completion.
- **Identity & Oracle Preservation:** Retains the exact same blocker identity, scope, and
  production-boundary oracle rather than inventing a new obligation or shifting goalposts.

## Observation-Level Partial Progress

For an admitted ordinary review on the current target, a bounded handoff preserves the
observation's own identity and associates it only when its admitted owner concern identity names an
exact concern with one selected blocker owner (or its canonical blocker reference). Distinct scope
anchors remain available for subconcerns of one compound correction. Sharing a requirement without
that exact correction-owner binding is retained as uncertainty, not progress. The original finding concern remains immutable
provenance rather than being treated as an observation ID. Demonstrated violations are rendered
as current requested corrections only when the admitted observation states a concrete expected
correction outcome separately from its canonical boundary and optional boundary description. A
boundary name alone remains uncertain and cannot authorize an instruction. The
blocker's original compound scope and outcome remain explicitly non-instructional provenance and
are never substituted for a narrower observation outcome, while
independently established concerns are retained as completed context and are explicitly not
requested again. Contradictory, stale, partial, or otherwise undecided observations do not
silently remove an owner and do not become guessed correction instructions. If scoped evidence
leaves only verification work, the controller sends no new repair task; the existing blocker and
merge gates remain unchanged.

## Incremental Rereview & Coverage Carry-Forward

- **Initial Full Assessment:** Initial validation assesses every explicit requirement in the
  manifest against all changed files.
- **Focused Incremental Revalidation:** Incremental rereview revalidates open blockers and
  requirements whose behavior or prior evidence could be affected by the corrective diff,
  including shared state, persistence, synchronization, and production-boundary effects.
- **Evidence-Based Carry-Forward:** Unaffected prior coverage is carried forward only when
  accompanied by recorded unchanged-path evidence. An unverified requirement or invalid prior
  proof is never marked `VERIFIED` merely because no new change touched its file.
- **No Broad Re-exploration:** Rereviews do not restart broad exploratory testing. New
  rereview blockers require a demonstrated material explicit-requirement violation or a
  justified bounded test-oracle gap.
- **Real Regressions Preserved:** Genuinely demonstrated regressions caused by corrective
  changes are reported immediately; bounded rereview never hides real defects to force
  convergence.

## Strict Stopping Conditions & Merging Gates

Repair attempts stop only when:
1. Every applicable canonical blocker is independently resolved (`VERIFIED_CORRECTION`) or
   invalidated (`AUTHORIZED_INVALIDATION`).
2. All affected requirements are revalidated on the current head.
3. Unaffected coverage is validly carried forward with unchanged-path evidence.
4. No material specification or evidence gap remains.

Conversely, an omitted unresolved blocker, missing evidence, or retry exhaustion is never
converted into `PASS` or permission to merge.

## Current diagnostic evidence at the implementation handoff

The bundle's existing `current_evidence` field is included in the rendered repair
payload only when its availability is KNOWN and it belongs to the reviewed head.
Snapshot assembly selects it from a transition at that exact head; older transition
evidence is not relabeled as current. The renderer caps the diagnostic summary,
applies the ordinary configured-credential/token redaction policy, and drops rows
containing local artifact paths, private/non-native URLs or raw timestamped CI
output. Native GitHub Actions run/attempt/job links for the bound repository and
compact functional observations can be forwarded without filesystem locators.
The field is explicitly diagnostic context, not additional correction scope. It
cannot create a blocker, change qualified Requirements, establish verification,
renew delivery or authorize a send. Original correction scope, owned concerns,
observed-progress subsets, target binding and existing sender fences remain in
force. An unavailable or omitted diagnostic is never a new repair instruction.

This fixes the ordinary cloud bounded-bundle route discarding retained execution
observations before provider transport. Local validated finding bodies already
carry their substantive evidence; the same renderer is used for their canonical
bundle context without changing their admission or delivery rules.

## Universal Bounded Semantics

The bounded bundle contract governs all repair and rereview pathways:
- Local test-fix and repair prompts
- Codex Cloud, Jules, and Claude task follow-ups
- Ordinary review-repair routing of canonical findings
- Cached report replay and audit inspection
- Incremental reviewer prompt assembly

When bundle data is absent or stale, actionable delivery is deferred rather than falling
back to raw comment strings. Unrelated initial provider-instruction slots remain unchanged.


## Implementation review cannot add requirements

Ordinary review, focused verification, rereview and Strong Audit must cite the
currently adopted requirement or applicable pre-existing binding contract for
each blocker and demonstrate a concrete violation or false success. A verification
note or prudent technique cannot narrow the permitted solutions. Optional advice
must stay outside findings and specification gaps and cannot change PASS to
NEEDS_FIX, affect another verdict or block merge.

For example, disposable searchable copies of redacted evidence may be writable
when the contract leaves permissions open. Reviewers still check completeness,
provenance, redaction, original evidence and integrity, along with all applicable
security policies, CI gates and existing tests.

Implementation and repair agents must explicitly refuse only the added demand,
identify it and cite the governing requirement in their permitted response.
Continue valid corrections without silently changing scope. Refer genuine new
scope for a formal specification amendment or separate Issue. Owners can still
select or amend requirements through formal specification review.

## Necessary specification changes

When a change is genuinely necessary, reviewers must present a separate
specification-change proposal for formal owner-authorized adoption or amendment.
Identify the current requirement or gap, the precise proposed change, concrete
reasons and evidence, impact, and work that can continue unchanged. Review
cannot adopt the proposal, require its implementation or turn it into a merge
gate. A demonstrated violation of a current requirement remains a normal finding.

If a material contradiction, infeasibility or existing safety or quality
requirement prevents safe continuation, explain the constraint and evidence
and identify the decision as pending. Ordinary review records the question in
`specification_gaps` and the proposed change in `candidate_options`. The existing
gap hold on automatic merge applies even when defined requirements pass.
Missing evidence alone calls for verification.

Focused review and Strong Audit keep their assigned scope and response formats.
Use available rationale or evidence for the proposal and `INCONCLUSIVE` where
supported if verification cannot proceed. Preserve required findings for
conflicts with existing guarantees. Implementers report the pending decision
and its basis, defer only affected work and continue valid corrections.
