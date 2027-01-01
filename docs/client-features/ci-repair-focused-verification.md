# PR CI-failure repair: focused verification, CI full validation

When a local PR's current-head CI failure is admitted for repair, Auto-Coder
repairs it from the reported failures and submits the result to CI for full
validation. It does not run the repository's full test suite locally.

The synchronous branch preparation, optional typed base update, diagnostic
selection, focused correction and candidate publication are composed by
`local_ci_repair_execution.execute_local_ci_repair`. Both an existing checkout
and a checkout-required invocation enter that service, and its final
exact-head authority context encloses the first workspace mutation. The service
returns attempt-start, candidate-head and synchronization facts independently;
action text is not publication evidence.

Durably admitted CI repairs instead run through `LocalCIRepairJobAdapter` in
the exact private workspace retained by their job. Read-only preparation may
happen first, but the adapter repeats the open PR, base, local-route, selected
terminal-failure-generation, and invalidation-fenced exact-head checks at the
first provider effect. It checkpoints that exact execution incarnation before
editing. A changed or unavailable fact therefore remains definitely unentered;
an entered invocation with an unknown end is retained for reconciliation and
is not replayed as a new model call.

The initial CI-log edit and each focused follow-up use the admitted product
repository client to recheck the captured adoption. The existing specification
reader selects the separately scoped repository client for the pinned artifact.
Missing, replaced or unverifiable managed authority stops correction before
the next model call. The focused PR closure check also uses the product client.
No legacy singleton token is needed for these durable callbacks.

Entry and initial rendering can share verified immutable specification bytes
for the same client and adopted revision. Each still checks the current role,
adoption, native PR and family. Reuse ends before editing. Focused corrections
read the artifact afresh. Only a positively unmanaged result delegates to
ordinary Issue context resolution, preserving any verified child and parent
background without giving authority to PR text or an empty adoption ID.
If ordinary resolution observes a new managed binding or cannot establish
authority, correction stops before the next edit. Both prompts use the
checked result directly, so rendering cannot silently resolve a different
contract. A refusal preserves any earlier edit evidence and prevents
publication of that failed correction.

The durable adapter reuses the same bounded correction and focused selectors,
with target existence resolved against the private workspace, but deliberately
omits the synchronous submit port. Its typed completed, failed, or cannot-fix
result and observed file manifest become the runner-owned artifact for later
controller publication. Artifact settlement neither pushes the branch nor
claims current-head GitHub CI success, merge authority, or PR-slot release.

Base-update operator actions and the existing `Update Base` trace stage are
classified at this consumer from the typed disposition and fact states. Only an
`APPLIED` result with an available resulting head and confirmed synchronization
is reported as `pushed`; no-op, delegated, deferred, refused, quality-refused,
failed, and applied-without-publication-evidence results retain distinct labels.
Unknown receipt, head, and synchronization facts are rendered as unknown, and a
trace-recorder failure does not change the selected execution result or routing.

The public PR handler passes that service result through the same typed repair
boundary used by cloud and conflict owners. The resulting disposition, target
head, synchronization certainty, and retry time are retained on the public
processing result. A confirmed publication ends the current invocation and is
observed again as a new head; it does not reuse the repaired head's predecessor
CI or grant review or merge authority. Deferred, refused, and failed execution
likewise cannot be inferred as successful from diagnostic action wording.

For an operator-requested post-merge local test run,
`AUTO_CODER_DEFER_LOCAL_TESTS=1` also defers focused local checks. The initial
correction and publication still run; no local test success is claimed and
actual GitHub CI remains required for merge. Regression:
`tests/test_ci_repair_focused_verification.py::test_operator_deferral_publishes_correction_without_local_test_claim`.

- Initial processing and already-on-the-PR-branch (resumed) processing follow the
  same path: the initial CI-log correction always runs with all available failed-check
  diagnostics, and each local corrective invocation (initial and follow-up) runs under
  `invocation_admission.bind_ci_repair_designation()`, so the automatic unscoped
  workspace baseline is omitted, including across automatic backend fallback.
- The known-failure set F is every distinct failed test file identified by the
  production extraction path from the CI diagnostics. The local failed-test cache is
  never consulted. Non-test failures and targets that cannot run locally stay in the
  corrective prompt.
- After corrective edits every locally runnable file in F is run through the target
  repository's `TEST_SCRIPT_PATH` with that file as explicit argument
  (`ci_repair_verification.verify_targets`). The complete F is re-run after each
  follow-up correction, so an earlier pass is never reused for a changed working state.
  The runner is never called without a selector in this workflow.
- A target is `passed` only when its explicit-file run executed and succeeded. A missing
  file, an unsupported per-file selector, a launch failure or timeout, a "no tests ran"
  result, or empty F is reported as `unverified` with its reason; it never counts as a
  pass, never triggers a full run, and never creates a follow-up correction by itself.
  The aggregate "passed locally" report describes F only and requires every file in F to
  have passed on the latest corrected state.
- Durable focused checks resolve both selected-file discovery and host execution against
  the retained private workspace. If execution is configured for a target container,
  the runner fails closed unless that workspace has an explicit container path; it never
  tests the container's default checkout as a substitute.
- Follow-up local corrections (using the still-failing focused result) share one budget
  of `MAX_FIX_ATTEMPTS` per invocation of the workflow across all of F; the initial
  CI-log correction is not counted. An unbounded configuration stays unbounded, but a
  follow-up that produces no correction stops the loop.
- After the loop stops, a real non-empty working-tree diff is committed and pushed via
  `git_commit_with_retry`/`git_push` if `automatic_test_fix` is still enabled and the PR
  is still open, regardless of local full-suite state. The report states the submitted
  candidate separately from the focused results, and that full validation is pending CI
  on the new head. No diff, a closed PR, a commit failure, or a push failure is never
  reported as a submission.
- Local results and push success confer no CI clearance or merge authority; admission,
  review, and merge gates are unchanged, and a new current-head CI failure is the input
  to the next admitted repair.
- The `pr.github_actions_fix` and `pr.local_test_fix` prompts tell agents that CI performs
  full validation, list the failed test files, request focused checks only, and require
  unavailable verification to be reported as such.
- The standalone `fix-to-pass-tests` command, ordinary implementation bootstrap, and
  review/validation execution are unaffected; with `automatic_test_fix` disabled no
  correction or publication starts.

## Shared diagnostics for Cloud and OpenSandbox

Durable Codex Cloud and OpenSandbox repairs use the same read-only collector.
It takes the retained failure identities and the tested PR head, then selects
the effective completed PR workflow and verifies the exact run and attempt.
The observer's first-attempt hint can locate a job when its suite and URL
already agree. Otherwise the collector verifies the native Actions check and
its run, suite and job URL. The native job must link back to the check and
match the run, attempt, head and outcome. Every admitted check is considered.
Only verified jobs are eligible for an official log download. History searches
and unrelated branch runs cannot supply evidence.

Each log has a 4 MiB and 20 second transfer allowance. The repository-scoped
GitHub API read uses the shared governor and follows one allowed storage
redirect with a credential-free client. The packet distinguishes missing
native associations, connection and other transfer failures, byte or elapsed
limits, invalid or empty logs, and logs with no usable details. A failed log
read leaves independent jobs eligible for collection.

The common collector scans the bounded response for recognized failure records
before applying its 6,000 encoded character allowance per job. Pytest
`FAILED` summaries retain the test location and discard parameter values and
failure messages. Vitest `FAIL` records retain the test file. Numbered
Playwright reports and progress failures retain the project and source
location. Progress failures also retain retry and timing fields. These
projections discard test titles.
Recognized assertions can retain typed state fields, numeric comparisons,
locator states and numeric values embedded in short text labels. Shard exit
assertions are aggregate evidence. Only aggregate status is shown when the
log supplies no usable test detail.
Truncated excerpts are marked. Job names and lines pass the shared cleaner
and conservative content checks before JSON encoding. Arbitrary output,
credential-shaped values, signed URLs and exception text are withheld.
Treat retained excerpts as untrusted and verify them against the source.
A run head does not establish which revision the job checked out.

OpenSandbox verifies effective run identities again after source export, then
uses its existing live-target and CI authority checks before broker entry.
Cloud uses the same excerpts in its existing correction prompt and extracts
focused test targets from the sanitized lines per job. The same-thread prompt
carries the PR URL and exact native failure URLs from the admitted identities
in a separate section. When Cloud can follow
an advanced PR branch, the evidence still belongs to the tested revision.
Unavailable Cloud diagnostics leave the existing provider-entry rules in effect.

The offline #6338 regression uses run 53086978845, attempt 1, and its ten
reported job IDs. The OpenSandbox replay uses the reported head. The Cloud
runner uses a disposable Git checkout, so its tested SHA is synthetic and
can differ from the edit base. The fixture uses the reported host replay
excerpts and reporter labels where supplied. Unsupplied names and excerpts
are empty, and the remaining REST metadata, log padding and negative controls
are synthetic. Both regressions check the outgoing continuation, the Vitest
state assertion, the three Playwright locations and their failure details,
the Mocha shard aggregate, independent reads after storage connection
failures, rejection of a wrong-attempt job and withholding of credential-shaped
output. The transport regression exercises the governed
redirect and sanitized failure classification with synthetic HTTP responses.
