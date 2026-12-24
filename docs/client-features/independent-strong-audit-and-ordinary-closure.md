# Independent strong audit and ordinary closure execution

`pr_review_execution.py` provides the role-bound reviewer execution consumed by
the durable two-tier PR review cycle. `STRONG_AUDIT` and `ORDINARY_CLOSURE` are
explicit roles even if configuration maps them to the same provider and model.
The strong role uses only `backend_strong_pr_adversarial_validation`; the
ordinary role retains the dedicated PR, general adversarial, then high-score
precedence. An absent, unusable, or exhausted strong route never falls through
to an ordinary route.

Every invocation is self-contained and bound to the requested head, reviewed
base, Requirements snapshot, strong-policy identity, round, and attempt.
Ordinary reviewers and Strong Audit can write reproductions, instrument source
and run focused checks in their private workspace. A check against experimentally
modified source must be identified as such. The verdict, finding status and
coverage assess the admitted commit. Reviewers return evidence to the
implementation owner and the controller discards experimental file changes.
Issue/specification review and explicitly read-only verification use the existing
no-edit policy. See [Editable PR review workspaces](editable-pr-reviewers.md).
Ordinary reviewers may still request focused dynamic checks through their
existing response protocol; execution success alone never proves semantic
Requirement coverage. The prompt/render regressions cover both permission modes.
Strong
audits start without prior verdicts, finding dispositions, or provider session
memory. Ordinary closure instead receives the immutable portable finding bundle,
its revision, current source and tests, and the complete audited-head-to-current-
head corrective diff.

Strong findings preserve their stable ID, exact Requirement references and
text, reachable counterexample, expected and actual behavior, evidence,
production boundary, consequence, and focused regression oracle. The controller
loads each body from the round’s contract snapshot before acceptance. A regression
gap also records the incorrect implementation admitted by existing tests and why
those tests remain green. Ordinary closure must return exactly one evidence-backed
`FIXED`, `INVALID`, `OPEN`, or `INCONCLUSIVE` disposition for every accepted
finding and separately classify cumulative scope as `BOUNDED`, `EXPANDED`, or
`UNKNOWN`. It may report new concrete findings. Ordinary `PASS` with `EXPANDED`
or semantically `UNKNOWN` scope remains a complete convergence result, but it
cannot produce closure evidence; production durably admits a renewed independent
strong audit. Only complete dispositions, no new findings, and evidence-backed
`BOUNDED` scope can produce closure evidence.

If the base, contract, or strong policy changes before the repair review, an
ordinary result that independently clears all other obligations admits a new
strong audit against the current target. It cannot certify closure against the
old target. The renewed audit preserves every retained finding, including when
it returns PASS; the next combined ordinary review receives those findings for
exact closure against the renewed round. Unavailable strong execution defers
without erasing findings or approving a merge. Regressions:
`test_base_advanced_before_review_renews_audit_without_erasing_findings` and
`test_renewed_strong_pass_preserves_open_findings_until_exact_closure`.
`test_renewed_pass_at_repair_head_closes_retained_findings_without_another_repair`
also drives the production reentry: a renewed PASS at the same repair head admits
exact closure of retained findings without dispatching another implementation.

For a valid Strong Audit `INCONCLUSIVE` with empty findings, the reviewer
reports one top-level `inconclusive_reason` code. The existing waiting reason
shows, for example, `strong reviewer returned INCONCLUSIVE (READ_EVIDENCE)`.
`READ_EVIDENCE` means necessary evidence could not be obtained, `RUNTIME`
means a necessary check could not run or finish, `CONTRACT` means a missing
or ambiguous requirement prevented a decision, and `OTHER` covers remaining
limits. Missing, unknown or malformed values become `UNSPECIFIED`. The
controller never infers a category from surrounding output or copies free
text into this reason. Earlier uncategorized responses cannot establish why
verification stopped.

A complete, identity-bound INCONCLUSIVE releases the claim and leaves a
durable merge-blocking wait. Ordinary PASS and green CI cannot substitute
for Strong evidence. No finding, repair or publication follows. Reconsidering
the same opening, head, reviewed base, contract and policy after restart or
elapsed time reuses the wait before route selection. The normal PR worker
records the saved validation wait without a periodic audit retry. The cycle
also recognizes the exact categorized waits written before #3451.

One legacy case has a later checkout configuration read failure in the
current wait. The controller defers when the initial opening has only a
continuous series of automatic RUNTIME rechecks ending in that exact
pre-dispatch failure, with no quota deadline, active work or accepted round.
The checkout error remains visible. It explains neither the earlier runtime
results nor whether the environment recovered. The legacy history has no
per-attempt policy hash. Only the current wait supplies P, so a policy switch
before the last checkout cannot be distinguished from continuity using this
record alone. A current typed wait takes precedence over legacy history.

A new opening or changed H/B/M/P permits independent review after applicable
ordinary convergence. After fixing a runtime problem on an unchanged target,
an authorized operator can use the existing single-PR `--only` with `--force`
to request fresh validation. This is a separate operation. The CLI rejects
force in review-without-merge mode. The reason code alone cannot establish the
failed check or prove recovery. Ordinary native environment recovery stays
scoped to its own evidence. Quota and operational retries remain independent.
When the final target read fails, the bound response can resume that read
without another invocation. The synthetic regression
`test_strong_inconclusive_wait_reason` covers the prompt, parser and wait.

### Contract identity in the reviewer response

New PR invocations use an exact string of at most ten characters for
`contract_identity`. Strong uses `S` and the claim's PR transition version.
Ordinary closure uses `C` and the registered attempt sequence. Both counters
advance under their controller locks across retries and reopenings. The two
roles have separate prefixes. Values above 999999999 cannot be presented.
No digest prefix, response-chosen alias or historical lookup is accepted.

The controller checks the complete contract against the claim or accepted
round before rendering and retains the immutable invocation through parsing.
The label only has meaning with that invocation, including its repository,
PR, head, round and attempt. A changed snapshot, including a different adopted
revision at the same head, invalidates the binding. Historical inputs issued
with the full identity still require exact full equality. Pending Strong
results already contain parsed evidence and require no echo translation.
Results, correction evidence, publication and final target checks continue
using the full controller identity. No trace event fields or stages change.

Strong responses must echo `round_id`, `attempt_id`, `head_sha`, `base_sha`,
`contract_identity`, `policy_identity` and `finding_set_revision`. The controller
supplies `repository`, `pr_number`, `open_epoch`, `attempt_sequence` and
`audited_head_sha`. A short-label response may omit these five fields.
If present, they must match the controller's values and JSON types.

The output parser validates every execution identity and required field. Invalid,
stale, incomplete, contradictory, or unavailable output becomes an explicit
non-complete diagnostic, never PASS. Before schema validation, normalization
removes only recognized Claude CLI transport wrappers and Markdown presentation
wrappers without synthesizing review content. A Claude `stream-json` capture must
contain a `system/init` event and exactly one terminal successful `result` event
as its last line, while a `--output-format json` capture must be a single
successful `result` envelope; the envelope's result string is the sole
authoritative answer and transport failures never fall back to intermediate
messages or transcript fragments. The authoritative answer must contain exactly
one complete review object, optionally in one `json`-tagged fenced block, with no
competing candidates, duplicate members, top-level arrays, or repaired syntax.
Diagnostics distinguish transport, answer-JSON, and schema/identity failures with
concrete reasons, keep the original capture in the interaction log, and bound any
redacted preview to 2,000 characters. The result is evidence for the durable
lifecycle; it cannot publish reviews, close threads, mutate Issues, or merge.
The prompt specifies the exact portable finding keys and types, including
string evidence, a nonempty Requirement ID array, and the additional evidence
required for regression gaps. Prompt-schema regression tests pass the rendered
example with a known contract ID to the production parser.
The caller's `ReviewExecutionInput.mode` selects the response schema and supplies
the result's role. Model output need not echo `mode`; any returned mode field has
no authority to select a different schema or bypass closure requirements.
`tests/test_pr_review_execution.py` covers responses without a mode and attempts
to override the caller's role. Trace stages, routing, and durable result schemas
are unchanged: they continue to use the caller-owned role.

Production PR processing consumes `STRONG_PENDING` after an applicable ordinary
PASS. It atomically claims the durable phase, creates a detached exact-head
worktree at the audited head, resolves only the configured strong route, supplies
the complete base-to-head diff and Requirements contract, and durably accepts
the validated portable result. Unavailable, exhausted, inconclusive, failed,
and contended executions remain pending with diagnostic and retry evidence;
accepted results remain blocked on their separately owned publication or repair
effect and therefore do not grant merge authority.

The PR-head fetch alone does not guarantee that the reviewed base is present,
especially when the base branch has advanced or the checkout is shallow.
Before collecting strong-audit evidence, production verifies the exact base
commit and fetches that SHA from origin only when missing. This fetch does not
move branches or overwrite `FETCH_HEAD`; it never substitutes a newer base.
Fetch, commit-verification, diff, and tracked-path failures retain their distinct
exit codes and up to 2,000 redacted characters of Git diagnostics in the durable
waiting reason and existing dashboard trace. No reviewer is invoked without
the required evidence and no failed preparation grants PASS.

The production-origin regression suite also checks concurrent fixture lifetime:
child-thread boundary overrides finish before the enclosing flow restores its
overrides. An event-bound teardown barrier detects a leaked synthetic worktree
without relying on test ordering or sleeps. The subsequent real-Git shallow
checkout test still acquires the exact advanced base and preserves caller state;
a real unavailable-base fetch refuses without invoking the reviewer. These are
test-harness checks and add no production command, permission, or trace behavior.

Availability resolution applies the loaded `quota_selection.strategy` at its
initial candidate-classification boundary, consistently for issue, ordinary PR,
and strong PR routes. Consequently, `burst` keeps a Codex reviewer runnable while
weekly quota remains positive even below the surplus reserve, whereas zero quota
under `burst` and below-reserve quota under `surplus` remain exhausted. Unknown
quota and non-quota construction failures retain their existing unavailable,
non-exhausted behavior, and a strong route never borrows an ordinary fallback.
Positive Codex quota denied only by the surplus reserve is automatically
reobserved within thirty minutes or just after an earlier whole-day reserve
boundary. True exhaustion retains its provider-reset safeguard. An explicit
single-PR forced run may supersede a retained future deadline, but it still
performs fresh route resolution and every ordinary and strong applicability
gate before reviewer execution; the superseded wait remains durable evidence.
Usage-processing exceptions also require a fresh target/open-incarnation check
before replacing that wait. A stale or unconfirmable target restores only the
still-owned selected wait, without overwriting a newer controller. An error for
a confirmed current target retains the existing non-complete diagnostic and
bounded retry wake; it never admits a reviewer. This is observability-neutral:
the existing pending outcome, wait reason/history and retry diagnostics retain
their schema and production-to-dashboard path.

When accepted strong findings survive into a later head, production processing
does not run a separate closure-only reviewer. Instead, before the one ordinary
validation of that head is invoked, `_capture_ordinary_closure_input()` captures
the authoritative closure context from the durable review cycle (never from the
GitHub thread or reviewer-session view): repository, PR, open epoch, the
registered ordinary attempt ID and sequence, H2/B/M/P, the accepted strong
round and audited H0, the complete outstanding finding bundle and its revision,
and the cumulative H0-to-H2 diff (an empty diff is reported as observed
evidence, so a same-head correction or rebuttal needs no artificial new head).
That context rides with the same ordinary invocation that performs the normal
Requirements/code/test review, which returns the ordinary verdict and a
`closure_assessment` together. The retained semantic result is the ordinary
review with the accepted findings under closure settled, so independent
blockers still count and closure is reachable before any effective PASS.

`_apply_ordinary_closure_evidence()` then durably retains that result through
`OrdinaryClosureEvidence` (retention precedes and survives any observation
failure) and applies it to the owning cycle against a freshly observed H/B/M/P,
the attempt fence, and the strict head read. No model is called after the
ordinary result. A missing or malformed assessment, an `OPEN`/omitted/
`INCONCLUSIVE` disposition, or an independent ordinary blocker certifies nothing
and is reported as unavailable or retained; it never triggers an immediate
closure-only fallback. A later normally admitted retry for genuinely incomplete
validation uses the same combined path, and a complete assessment spends the
single closure-aware review of its corrective generation (the existing
`closure_attempts` record), so repeated scheduling cannot repeat it.

Before any same-head cache or ordinary-PASS shortcut and before a reviewer is
admitted (`_resume_closure_before_admission()`), retained sources are
reconciled without a model: outstanding certification, bookkeeping and
publication resume; an accepted retained semantic PASS at the current head is
reused rather than re-reviewed; a legacy ordinary PASS with closure still
outstanding and no retained assessment triggers one combined closure-aware
revalidation; and an unreadable target or store defers with the evidence
retained (a normal retry resumes it; `--force` may still start a fresh attempt,
which carries the same closure context). Bounded convergence records a pending
closure certification; expanded or semantically unknown convergence records the
non-closing assessment and requires a renewed strong round.

The authoritative target observation used for application and reconciliation is
one strict (cache-bypassing) read of the live PR metadata: head and base come
from that read, and the Requirements snapshot and strong policy are resolved
from the same refreshed metadata, never from the `pr_data` captured when
processing began. A base that advanced or was retargeted while the reviewer ran
therefore refuses the stale assessment (the source is rejected and journaled).

When closure was accepted from a retained semantic ordinary PASS whose attempt is
still the newest for the head, but the published review for the head is absent
or a stale non-pass headline (for example BLOCKED/CLOSURE_ACCEPTANCE published
before a transient observation outage cleared), processing rebuilds that
attempt's complete ordinary result from the retained payload
(`restore_ordinary_result()`), re-derives the accepted-finding projection from
the owning stores and runs the normal effective-decision, publication and
thread-resolution path with that result. The existing attempt is consumed (no
new attempt is registered), the audit trail records a REUSED observation, no
reviewer is invoked, and no repair is replayed for the already closed finding.

Dependent effects of an accepted closure need the closure source's current
ordinary-attempt authority: the closure itself is never reopened, but the
closure publication (checked before any transport work, so an uncertain receipt
is preserved for the same effect) and the reuse of the closure completion as
merge authority wait while a newer ordinary attempt for the head is running or
ended without a clean PASS, or the authoritative target changed.

After certification, a later verified ordinary approval can clear the wait caused
by a terminal execution or observation admission ERROR (#3244). The controller
records the absence of blocking evidence and the reviewed target with each
eligible published attempt. The successor must start after the ERROR finishes,
cover the contract and receive effective approval. The successor must match
the repository, PR, open epoch, head, base, contract, policy, Strong round
and finding revision. The [historical recovery checks](durable-ordinary-closure-evidence.md#historical-execution-errors)
also support an earlier pair of published attempts without the new fields.
Status alone, unfinished work or a substantive finding keeps recovery blocked.
No attempt is rewritten. Reentry resumes the original accepted publication and
requires its authenticated acknowledgement and the normal independent merge checks.

The closure publication is derived deterministically from the accepted ordinary
source and names its real ordinary attempt, evaluated head and actual reviewer
and states that it consumed an existing attempt without an additional model
execution. An unconfirmed publication resumes through the existing effect owner
and its acknowledgement; semantic certification alone is never merge authority.
Trace events use the `pr.ordinary-closure` stage and expose the head, backend,
`evidence_status`, `source_attempt_id`, `source_attempt_sequence`,
`additional_model_execution` (always `false`), `renewed_strong_required`, the
publication result, and the acceptance/defer reason.

Model JSON responses use `result` for both Strong and ordinary closure decisions. Internal typed and durable verdict attributes retain their existing representation. Ordinary coverage, Strong findings and closure findings accept `REQ-NNN` when unique in the full bound contract. Otherwise use `#<issue>/REQ-NNN`. Accepted records retain qualified references and controller-supplied bodies. Historical records keep their original bindings.

`tests/test_strong_audit_origins.py` connects the explicit
`AutomationEngine.process_single(..., explicit_only=True, force=True)` origin
and the durable invalidation worker to the actual PR processor, repository
configuration files, provider-shaped account parser, quota selector, strong
resolver, detached Git worktrees and cycle/effect stores. Controlled clocks
cover the 30-minute successor and earlier/exact reserve boundary, including
queue normalization to a strictly future wake and retention of the exact cycle
deadline. Two-controller barriers exercise both stale selected waits and live
strong ownership; write faults before and after admission persistence exercise
reconstruction without erasing a wait or duplicating execution. Only external
GitHub, usage and reviewer transports and time/fault barriers are substituted.
These regressions change no processing origin, trace event, routing or dashboard
schema; existing `pr.strong-audit` and `pr.two-tier-review-effect` emissions and
redacted diagnostics remain the production observability contract.

## Independent CI input

For a new Strong invocation, including renewal, the controller opens a private
read phase after admission and Git preparation. It observes checks and workflows
for the pinned repository, PR and head. It uses the
[native job collector](adversarial-ci-job-evidence.md) with the existing read
credentials and archive limits, without publishing files or previews. This adds
one paginated observation and at most two run reads, four job pages and one
attempt archive plus redirect per observed run. An ineligible first run read
ends collection for that run before the catalog. No archive is needed without
an eligible job. Reaccepting a retained candidate performs no such collection.

The private observation stays active through workspace capture, final
automation admission, head verification and prompt rendering. At the local
handoff to the backend manager, the controller checks the original observation
and retires the private phase under the existing CI delivery barrier. A matching
accepted delivery or local fence replaces the selected packet with explicit
unavailable evidence and an empty job list. The controller renders that prompt
again without fetching CI or invoking another reviewer. It releases the
barrier before rendering again or calling the provider. Later events cannot
recall a dispatched prompt. Final review and merge checks remain independent.

Early exits also retire the private phase. A local fence leaves an outer
ordinary observation intact. Accepted deliveries still revoke all matching
active observations, including an outer one. Unrelated deliveries preserve
both. The regression `test_strong_dispatch_freshness` in
`tests/test_strong_ci_evidence.py` exercises durable acceptance, the production
review entry and backend manager with a synthetic client. Live normal E2E is
exempt for this correction and was not run.

The collector selects successful same-repository pull-request runs confirmed
on both reads. Each successful job needs a complete attributable log and a
verified first checkout. A standalone checkout must identify the pinned head.
For a synthetic checkout the native checkout action must show this PR's merge
ref, a unique merge message for the reviewed head and the logged parent,
and the actual Git SHA. The controller keeps two separate base coordinates.

* `reviewed_base_sha` remains the admitted base. Both native run reads must
  associate the PR with that base and the same branch. Strict open PR reads
  must confirm the repository, PR, head, recorded base and branch.
* `canonical_base_sha` is the current base branch tip. It must equal the
  logged parent. The [canonical checkout proof](reviewer-requested-ci-repetitions.md)
  checks the strict merge SHA and canonical head, base and PR merge refs
  before and after reading the commit using existing read credentials.
  Its SHA must equal the checkout and its only parents must be the canonical
  base followed by the admitted head.

A difference between these coordinates is permitted only for supporting
merge context. It never updates the reviewed diff, retargets review or proves
execution on the recorded base/head pair. The Strong packet carries both
coordinates and the ordered parents in `native_merge_proof`.

This costs at most two strict PR reads, six ref reads and one commit read
across the collection, before final run and observation checks. Missing
authority, multiple candidate merge SHAs or failed proof withholds merge
evidence. Supersession discards the packet. Independent verified jobs can
survive unrelated missing evidence. Review continues on unavailable evidence.

The prompt distinguishes `standalone_head` from
`synthetic_merge_supporting_only` and includes the tested `checkout_sha`.
It contains at most eight jobs and 16,000 JSON characters. Jobs with more
than 64 steps are omitted. Locate a job using the restricted workflow path,
run, attempt, native job ID and optional identifier-shaped job label. Each
step includes its native number, SHA-256 of the exact UTF-8 display name,
native conclusion and sorted search terms drawn from Requirement hints and
fixed test categories. Step overlap helps prioritize relevant later jobs
before the cap. The terms and job labels are untrusted search aids. Look up
the literal step in the workflow and any called workflow at the tested SHA.
No raw step names, commands, log lines, provider diagnostics, ordinary
assessments or approval enter the packet. Later steps may replace source.
A successful step alone proves neither named assertions nor coverage.

### Regression evidence and limits

The operator verified a PR where the strict PR and run association recorded
an older base while the current merge commit had the canonical base and
admitted head as its ordered parents. The native job log and versioned
workflow identified a successful regression step. Those observations alone
cannot establish complete archive delivery.

`tests/test_strong_ci_evidence.py` uses fictional coordinates, job labels,
log lines and ZIP members. The production Strong entry test uses temporary
Git commits and a synthetic reviewer transport. Separate archive tests
require one complete, uniquely attributable job root from the exact attempt.
A step file, duplicate root, mismatched job head, attempt or repository
cannot supply proof. The actual attempt ZIP, complete catalog, size limits
and final prompt delivery for the historical run remain unverified.

This input changes no gate, execution permission, outcome, retry or trace
schema. The existing Strong stage still reports the independent review
result. No CI state is written back to the gate.
