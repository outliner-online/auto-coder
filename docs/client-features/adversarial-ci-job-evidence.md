# Native CI job evidence for adversarial review

Ordinary adversarial validation supplies native GitHub Actions job metadata and
redacted execution-log excerpts in its initial prompt, target-correction prompts
and recorded-gap completion prompt. Successful jobs are included: this collector
does not apply the failed-step filtering used by CI repair.

Collection starts from the production observation for the admitted repository,
PR and head. It selects only the greatest observed attempt for each distinct
workflow run, checks the current native run and exact-attempt job identities, and
checks the run again after downloading logs. A mismatched job does not contribute a log. A native run/attempt conflict or
read-phase invalidation discards all collected logs and labels the aggregate
evidence superseded before prompt delivery. Later
correction boundaries collect again from their refreshed observation.

The normal public PR entry needs no caller-created CI phase. After successful
ordinary admission, a complete matching native workflow observation permits at
most one fresh governed exact-head observation in a short phase shared with
initial evidence collection. This phase closes before reviewer invocation. An
already active caller phase reuses its current observation without another
observation read; fenced evidence in that phase stays superseded and cannot
trigger the unscoped-entry read. The caller phase is fenced after collection,
before reviewer dispatch. A deferred or unavailable fresh read delivers explicit
unavailable evidence and never falls back to the earlier logs. This packet does
not replace the carried status used by correction or final native CI gates.

Evidence identifies observation cycle/epoch, workflow path, run/attempt,
associated head, and job ID/name/status/conclusion. The actual checkout is
explicitly unknown: a run's head association does not establish what its checkout
step used. In particular a PR workflow can test a synthetic merge commit.
Logs remain execution evidence for the reviewer to interpret. They do not
populate named-test success, mark Requirements VERIFIED, close findings, or
change CI/merge eligibility.

## Collection limits and retrieval priority

One collection reads at most four observed runs, one page of 25 jobs per run,
and eight job logs. Each run uses two native run reads and one job-catalog read,
so collection makes at most 20 provider calls. The catalog retains metadata for
every admitted page entry even when its log cannot be retrieved. Omitted run
count and the first 25 omitted run IDs, per-run omitted job count, and each
omitted/pending/unavailable/mismatched log disposition are explicit. A malformed
or incomplete catalog is rejected, not described as empty complete evidence.

The collector reads all selected job catalogs before choosing logs. Changed
paths, Requirement text and Issue context supply lexical retrieval hints, capped
at 16,000 input characters and 128 distinct words of at least four characters.
Common generic words are excluded. Workflows are ordered by hint overlap with
their paths; admitted jobs are ordered globally by overlap with job name and
workflow path. Stable catalog order breaks ties. This best-effort priority can
reach a relevant later job without spending the log budget on earlier guards.
It does not guarantee that every relevant job is selected, reach jobs beyond the
catalog budget, or prove that a named test ran. No additional model call selects
jobs, and no hint or name grants execution/Requirement authority.

The existing authenticated download transport returns a complete response;
default inline log processing/decompression is limited to 256 KiB per response and
20 ZIP members. The explicit local file profile below has a separate bounded byte
budget. Oversized ZIP responses are rejected. Plain-text responses
retain their actual source beginning and end before both byte and character
truncation, with an explicit omitted-middle marker. Partial lines at byte-budget
boundaries are discarded before redaction so a cut cannot expose an unrecognized
secret fragment; character excerpts are selected only after redaction. Prompt excerpts are at most
4,000 characters per job and 24,000 log characters per collection. Archive
members retain provider order; if the byte/member budget prevents reaching their
end, the excerpt explicitly reports that the source tail is unavailable.
When retained redacted text has a hint-matching inner line, the character
excerpt reserves short head/tail sections and one context window around the
highest-overlap line: up to two preceding and twelve following lines. Later
occurrences break ties. The same character cap covers the window and explicit
omission markers, and the excerpt scope identifies hint sampling. This can keep
a spec execution line and adjacent scenario/summary output when post-job cleanup
occupies the final lines. It remains best-effort selection from the accepted
byte regions, without asserting target success or complete log coverage.
Provider text metadata is capped at 300 characters with an explicit truncation
marker. These are collection and presentation budgets, not claims about complete
test coverage or an HTTP transfer-size limit. Available excerpts and their
dispositions are captured as part of the existing validation prompt evidence.

Retrieval errors are diagnostics. They neither establish a production defect nor
send an implementation repair by themselves; existing semantic review and
requirement-evidence handling decide the verdict. Final CI and independent-review
gates retain their existing authority.

## Local development file prototype (explicit opt-in)

Set `AUTO_CODER_LOCAL_CI_EVIDENCE_DIR` only in a local development process to an
existing owned directory with mode `0700`, without symlink path components.
With this variable unset or empty the existing excerpt behavior is unchanged.
No runtime configuration, workflow or gate enables this prototype by default.
The normal collector and initial/correction/completion renderer deliver a
`local_file` locator instead of inline job text when opted in. File delivery
failure is explicitly unavailable; it never silently falls back to inline text.

The directory opt-in selects a fixed local retention profile through the ordinary
collector: **4 MiB per job, at most eight logs / 32 MiB per collection**, with the
same 20-member archive limit. No Python limits override or additional setting is
needed. Unset/empty directory configuration keeps the default inline 256 KiB,
4,000-character/job and 24,000-character/collection limits unchanged. The local
profile supplies file references only, never larger inline excerpts. Collection
limits in the diagnostic packet record the selected profile.

Files contain the entire accepted redacted safe text before character sampling,
within those byte/member budgets. Redaction uses the ordinary token and
configured-credential policy. Redaction expansion is also bounded by the byte
budget. Oversized text retains bounded source regions with omission markers;
an archive prefix remains incomplete with its source tail unavailable. The
locator reports completeness and scope, not test success. Existing exact
repository/PR/head/run/attempt/job checks and post-download checks precede all
writes. Invalidation during publication removes the packet and exposes no
locator. Rejected runs/jobs never write log files.

Each packet uses a private generated directory and numeric
`run-<id>-attempt-<attempt>-job-<id>` filenames, independent of provider names or
archive members. Directories are `0700`; log and JSON manifest files are `0600`.
Existing collection limits cap a packet at eight bounded logs. A serialized
reservation caps retained packets at 16 per opt-in root (at most 512 MiB of log
text plus bounded manifests with this profile); the operator removes
old packets when finished. Files remain local and are not uploaded or committed.
Reviewers must share filesystem access; missing files are evidence gaps.

The compact locator gives paths, SHA-256 of the saved UTF-8 bytes, byte count,
scope and completeness. Its separate manifest records admitted identities and
explicitly unknown checkout provenance. The collector never infers a checkout SHA,
parent or head from text or metadata claims. The reviewer must independently
interpret the execution output. The locator also supplies a controller-built native
GitHub run/job permalink; attempt remains an explicit native identity. Structured
review output should cite this public source with compact observed functional facts
and remaining verification, never local file locators, raw log rows or private data.
A line or metadata claim is diagnostic, not automatic Requirement verification.

This opt-in is a process environment setting, exercised with the ordinary
`AutomationConfig` and public `process_pull_request` entry. It is not a shared
backend setting or a hosted CI switch. The ordinary reviewer route accepts local
synchronous review-capable backends; its exact-head validation worktree is bound
before backend invocation. Absolute locators require the same local filesystem and
OS access. Existing no-edit filesystem enforcement constrains writes; this feature
adds no filesystem rules, tools, network capabilities or remote filesystem access.
Unavailable access remains a gap. It does not add raw logs to implementation-provider payloads.

`pr.local_ci_evidence_review` is a local diagnostic prompt rendered through the
same prompt loader and normal evidence serializer. It asks for independent
file/line evidence without supplying expected checkout or test answers. It does
not invoke a reviewer or change ordinary review policy.

## Verification and observability

Run the focused production-prompt regressions with:

    INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_ci_review_evidence.py tests/test_adversarial_ci_evidence.py tests/test_effective_decision_pr_flow.py

The public-entry regression also checks exact initial prompt delivery, bounded
reads, scoped reuse, real fencing, changed attempts, and unavailable or deferred
reads without external requests. It retains INCONCLUSIVE review and no merge
despite successful native output.

These tests execute the native collector through ordinary prompt assembly with
controlled provider data, including invalidation, attempt mismatch, a relevant
job at catalog position 22, large-log source tails and unavailable logs. This
feature does not change processing outcomes, retry origins, stage schemas or
dashboard decisions. Existing validation prompt capture retains the delivered
evidence and debug logs identify collection cycle, disposition and request
count; neither is a new success/merge event.

The local prototype is observability-neutral: it changes only the diagnostic
job-log presentation after admission, while carried native status, processing
origins, decision outcomes, provider routing, resumption and trace schemas are
unchanged. Existing prompt capture records locators instead of log text in this
mode. No dashboard production-to-view event or success signal is added.

## Implementation handoff

An independently actionable structured finding still needs the ordinary typed
parser, effective decision, canonical ownership, confirmed publication, exact-head
admission and existing originating-route/dedup rules. Neither a local file nor a
diagnostic native COMMENT starts correction. The bounded bundle renderer now
includes its already-retained current diagnostic evidence (see
[Bounded correction contracts](bounded-correction-contracts.md)). It admits only
known evidence for the bundle's reviewed head and labels it as diagnostic context,
not additional correction scope. Raw timestamped rows, local artifact/path rows,
non-native artifact URLs and configured/pattern secrets are omitted or redacted;
compact native Actions permalinks and observed facts survive. Existing local
validated feedback already preserves the finding body. This change does not add
an LLM call or alter implementation, review, delivery or merge authority.

Run the focused producer-to-sender regressions with:

    INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_ci_evidence_implementation_handoff.py tests/test_ci_review_evidence.py tests/test_bounded_repair_bundle.py tests/test_pr_processor_adjudication_effects.py

The public-entry tests use sanitized synthetic functional Firefox-readiness data,
real native observation/collection and structured parsing, isolated canonical and
effective-decision stores, scripted native review publication and dummy transport
acceptance. They assert the exact emitted correction contains the bound head,
qualified Requirement, observed facts and native job link, with no inline/private
log dump. Diagnostic/insufficient evidence and changed heads send nothing; repeated
processing sends no duplicate. The local boundary is durable job admission; no
implementation job, model execution or publication is launched by these tests.
