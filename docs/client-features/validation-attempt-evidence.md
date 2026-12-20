# Attempt-bound validation evidence

Ordinary PR adversarial validation (the path reached from
`pr_processor._handle_pr_merge`, including when it is admitted through the
adversarial-validation scheduler) records one bounded, redacted diagnostic
record per native attempt so a mismatch (for example twelve returned `VERIFIED`
entries rejected as `unknown_requirement_coverage_id`) can be diagnosed without
rerunning the review. The record extends the existing non-authorizing
`ReviewAuditStore`; it adds no archive and no retention policy (a bounded public projection is
served separately by `GET /api/validation-attempts`, see
`public-diagnostic-api.md`), and it never gates, repairs, publishes or merges anything.

Code: `review_capture/validation_evidence.py` (capture), `review_audit.py`
(`validation_evidence` table, `record_validation_evidence`,
`get_validation_evidence`), hooks in `adversarial_validator.py`, allocation in
`review_capture/pr_adversarial_audit.py`.

## Identity

`begin_executed_review` receives the already allocated native `attempt_id` and
`attempt_sequence` and starts capture before any input is read. The record binds
repository, PR number, head/base SHA (base is `unavailable` when the PR payload
has none), scoped `review_id`, the controller `process_run_id`, and the
diagnostic `execution_id` only when an execution scope is bound. Missing values
are listed in `identity.unavailable`; nothing is guessed from timestamps, counts,
latest rows or provider sessions. A later independent attempt for the same
PR/head/session has its own attempt and review identity. The `build` section is
a copy of `observe_controller_artifact()` for the producing process (installed
version, embedded revision, origin, availability, reason).

## Phases and responses

* **input** (captured by `build_adversarial_validation_context` before
  reviewer submission; the cache-bypassing reconfirmation call does not
  overwrite it): SHA-256 and UTF-8 byte length of the PR body (with the supplied PR `updated_at` as `pr_source_updated_at`, `null` when absent), of each resolved
  Issue body (ordered, with repository/number, `source_updated_at` and
  `retrieval_mode` only when the retrieval supplied them, otherwise `null`) and of
  the linked-Issue-context representation; `rendered_pr_body` only when the clipped
  prompt form differs. `captured_at` is not freshness. No full text is stored and
  nothing is refetched.
* **manifests**: `supplied` (what the prompt contained) and `checked` (what the
  deterministic check used), each with `mode`, exact ordered IDs, per-entry
  requirement-text SHA-256, `count`, and `identity_sha256` over the versioned
  (`requirement-manifest-v1`) JSON `{"version", "entries":[[id,text],...]}`.
  Both manifests preserve the canonical spelling and qualification.
* **responses** (`r1`, `r2`, ...): one per semantic response consumed by the
  parser, with `stage` (`initial`, `target_correction`,
  `target_selection_correction`, `dynamic_check_followup`,
  `verification_probe_recovery`, `verification_probe_followup`, `evidence_completion`), the submitted prompt
  fingerprint recorded *before*
  invocation, `manifest_transmitted` and either `supplied_manifest_id` or
  `continues_manifest_id` (or `continues_unavailable_reason`), the review-scoped
  interaction IDs/backend/provider/requested model/reported model, verified only
  from the interaction set read before and after the invocation (an unreadable
  or unchanged set leaves it `unavailable_reason`, never guessed), the exact
  response fingerprint and state (`pending|nonempty|empty|unavailable`), the
  `semantic_payload` fingerprint only when CLI-envelope normalization changed it,
  and `parse` (state, failure category, `parsed_verdict` (the model's own label), `post_parse_verdict` (after the parser's finding precedence), returned
  `id/status` entries exactly as parsed, including duplicates and unknown IDs). A
  missing or failed parse has `returned_entries_observed: false`, never an empty
  successful coverage set.
* **coverage_checks**: each deterministic interpretation bound to one
  `response_id`, with expected/returned/missing/duplicate/unknown IDs and counts
  (returned evidence, never acceptance). Response rows preserve the submitted IDs, while checks use resolved IDs for unique short references. Checks record `verdict_before` (parsed) and
  `verdict_after` (controller), and the diagnostic category/reason. A branch that
  does not check records `performed: false` with `not_performed_reason`.
* **verification_execution**: the latest controller-observed metadata-only
  test/probe receipt, captured before semantic follow-up and updated with its
  final phase/adjudication status. Completed execution survives reviewer failure.
  The optional `probe` object carries candidate and policy identities, observed
  classifier probabilities and decision, non-execution reason, preparation,
  release, settlement and evidence status. Generated source, captured streams
  and launch authority remain outside this diagnostic receipt.
  Optional `episode` records the review attempt, admitted snapshot and behavior
  digest, up to two candidates with explicit parent identities, alternative,
  budgets, observed execution and final evidence disposition. A submission
  can appear before classification completes. `probe_episode_id` preserves
  the origin of a native alternative if nested evidence is interrupted.
  Incomplete observations cannot authorize a replay. The selection prompt
  records a distinct phase and carries no semantic verdict.
* **ci_review_evidence_history**: up to four controller collection summaries with
  distinct observation, run/job retrieval and budget dispositions. Unknown
  omitted-job counts remain unknown; raw logs are excluded.
* **final**: the result returned to the caller, its `kind`
  (`semantic_response|local_without_semantic_response|exception`) and the
  `source_response_id` it came from. A later local override (including a failed follow-up or a dynamic-check
  rejection) clears the source link and never borrows an earlier response's
  coverage or model identity.

`completeness` is `partial` (with `unrecorded` listing absent sections) until the
final result is recorded, so an interrupted writer reads as explicitly partial,
not running, terminated or successful.

## Reuse, lookup and states

`get_validation_evidence(repository, pr_number, attempt_id=... | attempt_sequence=...)`
is an exact, indexed, read-only lookup. It returns the original `producer` row,
separate `reuse_observations` (a REUSED row only references the producer via
`reuse.source_review_id` when exactly known and never copies its build or input
evidence) and the `effects` attributed to each row's own `review_id`. Status:
`AVAILABLE`, `NOT_FOUND`, `PRE_FEATURE` (no extension table, or a legacy
evaluation retained the attempt without it), `UNSUPPORTED_SCHEMA`, `CORRUPT`,
`UNINITIALIZED`, `UNAVAILABLE`. Storage, repository isolation and restart
readability are those of the existing audit root
(`AUTO_CODER_REVIEW_AUDIT_ROOT`, default `~/.auto-coder/review_audit`).

## Limits and redaction

Each record is at most 256 KiB serialized UTF-8, 500 entries per collection and
2,000 characters per free-text value (short categorical labels keep 200
characters even at the smallest budget). Counts and digests are computed before
clipping; `limits.omissions` lists the per-section source/retained/omitted
counts, `limits.clipped_fields` the clipped text, and `limits.incomplete_reason`
a record that could not fit even in minimal form. Configured credential values
(environment variables whose names look like tokens/secrets) and the audit's
token families are redacted *before* clipping; absolute/home/drive paths and URLs
in free text become `[LOCATION]`. An identity changed by redaction, longer than
the text cap, or path/URL-like is never rewritten: it is replaced by
`{"omitted": true, "reason", "sha256", "byte_length"}`. Full bodies, prompts,
diffs, transcripts, environment and provider URLs are never stored; the existing
bounded `raw_response_preview` is separate and also redacts before clipping.

## Non-interference

Hooks are no-ops without a bound recorder, never raise, perform no GitHub, LLM
or provider request, and never change a prompt, backend call/route, attempt
allocation, verdict, retry, publication, merge or exception. The only value
written onto a business object is the diagnostic `source_response_id` on
`AdversarialValidationResult`. A write failure is logged and ignored.

## Observability

The optional `probe_capture` version 1 marker distinguishes a review with
no observed request from missing instrumentation. It records observed
submission counts, omissions, truncation and prior failed writes when
available. The controller's latest `verification_execution.episode` contains
the root and alternative links, exact Requirement IDs, target identity,
candidate and configuration digests, model and policy identities, observed
predicate scores and evidence resolution. Its strings use the existing exact
identity omission policy. This metadata adds no source, full prompts,
credentials or program output. A later failed write may leave a partial or
open earlier observation.

`ReviewAuditStore.get_probe_reviews` joins these records by repository, PR
and review ID. The [private dashboard](probe-admission-metrics.md) checks
the native attempt and target before attributing any outcomes. Neither
the marker nor the episode extends the public projection.

Verification facts also reach existing `pr.adversarial-validation` events and
dashboard detail evidence rows through the production processor. This does not
add a processing origin, event kind, retry or merge gate, nor expand the public
validation-attempt API schema. The public HTTP projection keeps its separate
bounded contract. See [verification outcomes](adversarial-verification-outcomes.md)
and [dashboard observability](../dashboard-observability.md) for actual
producer-to-view regressions.
