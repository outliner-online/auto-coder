# Reviewer-requested CI repetitions

The existing ordinary independent PR reviewer can request bounded evidence from
an existing trusted CI job. This is evidence acquisition inside the normal PR
review continuation, not a second review process, a repair request, or permission
to approve or merge. It does not run security probes, generated verification code,
workflow dispatches, arbitrary commands, or jobs selected from comments or logs.

## Controller opt-in and normal admission

The controller reads `~/.auto-coder/reviewer-ci-repeat.toml`. Absence disables
acquisition. The file is outside the product checkout and is not read from a PR.
The initial supported production profile is the existing Outliner direct-runner
job. A stable repository allowlist looks like this:

```toml
[[jobs]]
key = "bounded-os"
repository = "outliner-online/outliner"
workflow_id = 219345642
workflow_path = ".github/workflows/ci.yml"
job_name = "CI infrastructure / Verify bounded direct-runner OS acquisition"
scenario = "microsoft-unrelated-403"
requires_repeat = true
evidence_profile = "outliner-direct-runner-os-v1"
```

No PR, head, run, attempt, checkout or job ID needs operator discovery. An optional
`requirement_id` restricts requests further; normally omit it so the reviewer can
name the current adopted specification requirement. Unsupported profiles and
unknown fields fail closed. The configuration never changes installation grants.

For a single operator experiment, supply all three process-local environment
variables instead of configuring the normal home paths:

```sh
AUTO_CODER_CI_REPEAT_POLICY="$PWD/.agent-tmp/6129-policy.toml" \
AUTO_CODER_CI_REPEAT_LEDGER="$PWD/.agent-tmp/6129-ledger.sqlite3" \
AUTO_CODER_CI_REPEAT_TARGET='outliner-online/outliner#6129@5c0ef147c236d18997388cabcb42ef96088eda49' \
PYTHONPATH="$PWD/src" uv run auto-coder process-issues \
  --repo outliner-online/outliner \
  --only https://github.com/outliner-online/outliner/pull/6129 \
  --no-auto-merge --review-without-merge
```

Put the stable TOML policy above in that explicit policy file. Policy and ledger
paths must both be absolute, and the exact repository/PR/head target is required.
Other PRs, repositories and heads have this capability disabled in the scoped
process. Apply the same three-variable prefix to the read-only preflight and
each experiment continuation below. These are trusted operator process inputs,
never repository configuration or reviewer fields. They are not persisted to
normal settings, the all-PR daemon, Beta or Release. Partial/invalid overrides
fail closed; with all overrides absent, existing default paths apply.

`run_adversarial_validation` supplies this capability in the existing ordinary
review prompt after the normal authenticated independent reviewer admission. Only
the authoritative direct reviewer transport response can request acquisition:

```json
{"result":"REQUEST_CI_EVIDENCE","ci_repeat_request":{"job":"bounded-os","scenario":"microsoft-unrelated-403","head_sha":"<reviewed PR head>","context_identity":"<controller supplied validation snapshot>","requirement_id":"<current adopted requirement ID>","reason":"The adopted requirement needs repeated execution","total":2}}
```

The complete response must be this JSON document, optionally inside a recognized
provider event transport. Ordinary text, quoted documents, PR/source comments,
logs, shell text and prompt content do not grant execution authority. `total`
means total verified repetitions, not additional reruns. Missing total defaults
to two for repeat-required scenarios, otherwise one. Null, booleans, totals below
the scenario minimum and totals above three are rejected. Only adopted requirement
IDs in the reviewed context qualify. The response requests evidence and carries
no final verdict. One request is consumed per ordinary reviewer turn; its focused
continuation cannot recursively request more work.

At admission Auto-Coder resolves the configured workflow through native GitHub
REST workflow-run and exact-attempt job catalogs, bound to repository, PR and head.
It selects the newest matching native run, verifies the configured workflow ID,
path, PR association, source repository, job name and actual attempt, and obtains
the actual checkout from the native Checkout code step. Timestamp proximity is
never a substitute for those identities. Catalogs are complete within a 100-run
and 100-job bound; larger/incomplete catalogs block explicitly. The selected
run/job/original attempt/checkout binding is persisted and never rediscovered
after acceptance or restart. A stable-policy change cannot replace it.
Binding also reads strict current native PR number/state/repository/head/base
identity and the native repository Git commit endpoint for the official checkout.
The actual base is authenticated through `git/ref/heads/<validated base.ref>`;
the cached `base.sha` in `/pulls` is not branch-tip authority. The canonical
`git/ref/pull/<PR>/head` must match the strict head. The commit must be that exact
head, or the canonical `pull/<PR>/merge` ref and strict `merge_commit_sha` must
both match checkout, with ordered commit parents `[actual base, exact head]`.
Every ref response must return its exact name and a commit object with a full SHA.
A checkout printed by CI alone is not proof. Strict identity and canonical refs
are reread around commit proof; missing, mismatched or moving refs fail closed.
The verified base is frozen with the checkout; a retained binding without this
proof is non-authorizing. Subsequent attempts must use the frozen checkout.

## Existing production evidence profile

`reviewer_ci_profiles.py` owns the fixed `outliner-direct-runner-os-v1` reader.
It accepts the existing producer; no synthetic receipt or workflow modification
is required. Native jobs must have the exact configured name, run, head and
`run_attempt`. A job carried from an earlier attempt cannot count again.

The official native job log has a 4 MiB processing limit, supporting the actual
2,280,662-byte #6129 baseline. The reader binds `git log -1 --format=%H` and its
full SHA output to the successful **Checkout code** step. A PR workflow's synthetic
merge checkout is distinct from its associated PR head. Every repetition must
test the same actual checkout as the original immutable binding.

The native **Retain isolated acquisition evidence** step must successfully finalize
`direct-runner-os-regression-<run>-<attempt>` with one artifact ID. Auto-Coder reads
only the native `/repos/<repository>/actions/artifacts/<ID>` and `/zip` endpoints
derived from that receipt. Official metadata must agree on ID, name, run, head,
expiry and creation within the actual upload step. Reviewer URLs and file paths
are never used. Archives are limited to 4 MiB compressed, eight members and 8 MiB
expanded in total. Only the fixed member `direct-runner-os-regression-2.log` is
read in memory, at most 2 MiB; nothing is extracted to disk.

That member must contain exactly one `microsoft-unrelated-403` execution with
positive finite elapsed time strictly below 610000 ms and exit 0. Its scenario
block must contain exactly one each of `MICROSOFT_OVERLAP_FORBIDDEN_READY_REJECTED`,
`MICROSOFT_STALE_FORBIDDEN_OUTCOMES_REJECTED`,
`MICROSOFT_STALE_GENERIC_FAILURE_REJECTED`,
`MICROSOFT_UNRELATED_FIREFOX_LAUNCHED` and `MICROSOFT_UNRELATED_403_READY`.
Markers before that scenario or in another scenario do not count. The official
**Exercise real isolated package acquisition** step must independently corroborate
the same elapsed/exit summary, and native job/step success is also required.
Neither green metadata nor a log alone establishes successful execution.

Missing, expired, oversized, wrong-source or ambiguous evidence is unknown or an
environment block with a reason. A scoped setup failure is distinct from an
executed assertion failure. An actual exit/time assertion failure is retained,
never rerun until green, and can enter the reviewer's ordinary requirement-bound
non-pass assessment. A permission/setup/unknown result cannot become PASS or an
implementation-failure repair merely because evidence acquisition failed.

## Durable sends and evidence delivery

An HTTP 502 on the exact-attempt job catalog's 100-item read falls back to at
most five 20-item pages. The controller requires a coherent total and distinct
job IDs across the complete catalog, then verifies the selected native job and
attempt normally. Permission refusals do not use this fallback.

`~/.auto-coder/reviewer-ci-repeat.sqlite3` stores immutable bindings, structured
requests, per-attempt evidence packets, delivery digests and single-job send
receipts. SQLite transactions use full synchronous durability. The request,
original evidence and `send_unknown` intent commit before a non-idempotent
`POST /repos/<repository>/actions/jobs/<job_id>/rerun`. A native job can have only
one retained send, even under another policy key. There is no POST retry.
The existing `gh_cache` controller transport and normal Actions read/write
permissions are used; missing Actions write is an explicit environment block.

Accepted sends await official attempt readback. A crash before POST, lost POST
response, restart or repeated review invocation retains the intent and cannot
resubmit it. Unknown delivery has no time-based lease expiry. Readback must show
a new actual selected job and independently verify its evidence; omitted jobs
are not fresh evidence. Acquisition stops on assertion/setup/unknown outcomes.
Live head changes abandon stale work. Three is the hard bound from the admitted
original attempt, including observed unsuccessful attempts; no retry-until-green
loop exists. A request for three progresses one job rerun at a time and checks the
current reviewed context before each send.

An acquisition request immediately returns its controller receipt without another
preparatory model turn. Accepted/pending sends preserve realizable review context
and yield the worker/CI slot. Retryable native read failures (including 502 while
an accepted attempt runs) preserve the accepted/unknown send state and partial
packets, not a false terminal or permission failure. Actual 401/403 responses
remain explicit permission refusals. Verified terminal evidence is preserved.

Every proposed send, including one after small-page catalog fallback, uses the
[shared PR rerun checks](cancelled-pr-ci-recovery.md#claims-and-current-identity).
The controller checks the bound workflow's competing PR attempts after preparing
the write credential and rereads the open PR head last. A competing attempt
defers acquisition with `pending`. A changed head abandons it with `stale`.
Only a proven pre-send refusal can release the exact unsent reservation. No
alternative job, workflow or run is selected. Native rerun requests have no
atomic head condition, so changes after the last remote read remain possible.

After results are available, the logical reviewer continuation receives a bounded evidence packet
with run/job/attempt, head, actual checkout, scenario, status/reason, artifact and
log references, hashes and verified elapsed/exit/control facts. Raw logs never
enter this packet or these prompts. An outstanding acquisition remains
INCONCLUSIVE; no temporary PASS is emitted.

Before saved-result reuse, `pr_processor._coordinate_pr_review` refreshes only
retained requests, without sending more work there. Changed native evidence
re-enters the existing independent ordinary reviewer admission on the next normal
process continuation. Unchanged pending evidence admits no extra reviewer call
or POST. The next ordinary prompt gets the persisted evidence, including after
restart/provider-session replacement. This does not bypass admission limits,
canonical finding/closure authority, CI gates or the final merge gate. It is
separate from native-environment recovery, review-to-implementer feedback and
failed-CI repair routing.

A narrowly scoped evidence-only continuation in the public `_handle_pr_merge`
entry runs before CI cancellation, adjudication, conflict or red/unknown/pending
terminal routes can send effects. It activates only for retained repeat work.
Result delivery is evidence-only for green and non-green CI alike. The original
controller-owned request, exact repository/PR/head, adoption, requirement manifest,
validation snapshot, original backend/model and prior review context are stored
durably before POST. They must match current authoritative review input. Missing
saved context, stale targets and backend/model/context mismatch block delivery.

An authorized, supported original session uses existing session/workspace guards
(`same_session_resumed`). Otherwise the controller constructs a fresh READ-ONLY
turn of the original ordinary independent reviewer backend/model, with only that
backend eligible, automatic session resume disabled, and the preserved request,
prior context and official results (`review_context_restored`). Default local
Codex follows this second path. This is the same logical review, not the same
opaque conversation. BackendManager's session/workspace policy is unchanged.
No in-memory retention, sleeping worker or CI-slot lease is needed. A process
restart can restore the logical review from the ledger; missing saved context
fails closed rather than inventing conversation memory.

`review_contexts` stores the stable logical review ID and prior context;
`review_results` records delivery mode, response hash and resulting session ID
against that identity and the delivered evidence digest. Mode and logical review
IDs also appear in existing production trace facts. A fresh turn is explicitly
marked as restored context and never claimed as the old provider conversation.

That pass does not parse a verdict as approval, publish a review, settle findings,
execute dynamic checks, request another job, send implementation repair, or merge.
It acknowledges only the delivered evidence digest and returns Deferred. Even a
reviewer PASS response grants no authority in this evidence-only pass. Unchanged
delivered evidence causes no further reviewer call; the next normal pass resumes
ordinary CI and review gates. A red PR without retained/new repeat evidence keeps
its existing routing. Setup/unknown/assertion outcomes are delivered with the
original requirement and per-attempt facts; pending receipts wait without model
turns until later exact attempt evidence arrives.

## Focused verification and live operator procedure

Run the bounded offline regressions with the project's Python 3.12 environment:

```sh
INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only \
  tests/test_reviewer_ci_repeat.py tests/test_reviewer_ci_profiles.py \
  tests/test_effective_decision_pr_flow.py::test_public_ordinary_reviewer_requests_ci_repeat_and_resumes_with_evidence \
  tests/test_effective_decision_pr_flow.py::test_public_handle_delivers_repeat_evidence_before_red_unknown_routes_once \
  tests/test_effective_decision_pr_flow.py::test_unrelated_red_pr_without_repeat_request_keeps_existing_route
```

They cover stable discovery and fresh attempt artifacts through the public PR
entry, default/explicit totals, wrong source/head/attempt/checkout, timestamp-only
matching, absent/canned markers, strict time/exit assertions, setup/unknown states,
permission refusal, pre-POST crash, lost response, restart and duplicate prevention.
They use controlled native provider data and no external requests. Offline replay
of the supplied #6129 baseline also verifies its real log and archive. That bundle
does not include the artifact-metadata GET response; the local replay supplies
controlled metadata and is not a fresh native/live verification claim.

For an authorized operator's single #6129 live integration, use this checkout's
binary and the normal configured Controller and independent reviewer credentials:

1. Put the stable opt-in above in the explicit experiment policy file, and use
   the three-variable process prefix above for both preflight and continuation.
   Do not configure the normal home policy/ledger for this experiment. Read back the live
   canonical PR head and adopted #6112 contract; the expected head is
   `5c0ef147c236d18997388cabcb42ef96088eda49`. Do not edit credentials or grants.
2. Before permitting mutation in the live exercise, inspect the native binding
   and baseline evidence with this read-only preflight. It creates only an inert
   local binding, not a reviewer request or rerun obligation:

   ```sh
   PYTHONPATH="$PWD/src" uv run python - <<'PY'
   import json
   from auto_coder.reviewer_ci_repeat import configured_repeat_service
   from auto_coder.util.gh_cache import create_controller_client

   repo = "outliner-online/outliner"
   client = create_controller_client(repo)
   head = client.get_pull_request_head_sha_strict(repo, 6129)
   assert head == "5c0ef147c236d18997388cabcb42ef96088eda49", head
   service = configured_repeat_service(client, repo, 6129, head, "", ())
   print(json.dumps(service.inspect("bounded-os"), indent=2))
   PY
   ```

   For the supplied source, expect workflow `219345642`, run `48919672548`,
   original attempt `1`, job `150456060700`, actual checkout
   `27b11cf11084eada79ff143adcb095a8575047eb`, artifact `16593750289`, the fixed
   member above, and successful scenario evidence. Native checkout commit parents
   must be exactly `[7d6fb041419ac2085bd7b80efd4c606e6a2e0da6,
   5c0ef147c236d18997388cabcb42ef96088eda49]`, matching strict current PR base/head.
   If current native discovery
   selects another run, inspect its explicit binding before the live exercise.
   Do not substitute a raw URL or reset a retained send. Native permission,
   expiry or source failures must block the exercise.
3. Enter the existing normal independent review admission for that PR. The
   scoped merge-prohibited command is:

   ```sh
   PYTHONPATH="$PWD/src" uv run auto-coder process-issues \
     --repo outliner-online/outliner \
     --only https://github.com/outliner-online/outliner/pull/6129 \
     --no-auto-merge --review-without-merge
   ```

   Existing saved-result/admission/CI gates still apply; this option does not
   force a new review or bypass a blocked admission. The independent reviewer
   must return the structured request above with its actual supplied context,
   adopted REQ-006 ID and **total 2**. Do not create an execution request from a
   PR comment, stored log, or hand-written fake reviewer verdict.
4. The normal reviewer-request path durably admits exactly one selected-job
   rerun. Inspect the send receipt and official next-attempt selected job. No
   unselected job may be credited. Repeating the process while pending must not
   send again. Run the same scoped command when CI completes; the next normal
   reviewer prompt must contain both actual attempts, the original checkout,
   attempt-specific artifacts and verified scenario facts. The independent
   reviewer then decides the ordinary verdict. Environment limitations remain
   explicit non-results and do not route unrelated implementation repair.

This implementation was exercised offline only. Fresh GitHub artifact metadata,
Controller permission readback, live rerun acceptance and independent live
reviewer receipt remain the operator's live verification boundaries.
