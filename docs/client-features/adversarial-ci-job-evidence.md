# Native CI job evidence for adversarial review

Ordinary adversarial validation supplies native GitHub Actions job metadata and
redacted execution-log excerpts in its initial prompt, target-correction prompts
and recorded-gap completion prompt. Successful jobs are included: this collector
does not apply the failed-step filtering used by CI repair.

Collection starts from the production observation for the admitted repository,
PR and head. The initial ordinary PR review reuses the observation in a
caller-owned read phase while it remains current. On normal unscoped entry with complete
native workflow evidence, it makes one fresh exact-head observation in a short
read phase with the collector. The phase closes before reviewer dispatch.
This read supplies prompt diagnostics only. Review decisions and the final
merge gate keep their independent authority. The collector selects only the greatest observed attempt for each distinct
workflow run, checks the current native run and exact-attempt job identities, and
checks the run again after downloading logs. A mismatched job does not contribute a log. A native run/attempt conflict or
read-phase invalidation discards all collected logs and labels the aggregate
evidence superseded before prompt delivery. Later
correction boundaries collect again from their refreshed observation.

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
accepted log processing/decompression is limited to 256 KiB per response and
20 ZIP members. Oversized ZIP responses are rejected. Plain-text responses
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

## Verification and observability

Run the focused production-prompt regressions with:

    INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_ci_review_evidence.py tests/test_adversarial_ci_evidence.py

The unscoped public processing regression runs with:

    INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_effective_decision_pr_flow.py -k public_pr_collects_current_native_ci

These tests execute the native collector through ordinary prompt assembly with
controlled provider data, including invalidation, attempt mismatch, a relevant
job at catalog position 22, large-log source tails and unavailable logs. This
feature does not change processing outcomes, retry origins, stage schemas or
dashboard decisions. Existing validation prompt capture retains the delivered
evidence and debug logs identify collection cycle, disposition and request
count; neither is a new success/merge event.
