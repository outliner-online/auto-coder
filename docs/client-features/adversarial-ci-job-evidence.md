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

Opt-in [reviewer-requested CI repetitions](reviewer-requested-ci-repetitions.md)
adds a separate fixed evidence profile for a controller-allowed existing job.
That acquisition uses native step checkout proof and an attempt-bound official
artifact; this generic prompt-excerpt collector does not grant rerun authority
or named-scenario credit. Both feed the existing ordinary reviewer continuation.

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
Common generic words are excluded. Before applying the run cap, workflows are
ordered by the greatest hint overlap of a check name whose corroborated native
workflow ID, run ID and attempt match the latest observed execution in the same
current repository/PR/head snapshot. Unknown attempts, unresolved associations
and diagnostic facts supply no such priority. Path overlap, workflow path and
run ID provide deterministic fallback. No display name supplies an association.
Admitted jobs are ordered globally by overlap with their native job names first,
then combined name/path overlap. Stable catalog order breaks ties. All candidate
jobs must still pass the existing native run/attempt/head checks. This best-effort priority can
reach a relevant later job without spending the log budget on earlier guards.
It does not guarantee that every relevant job is selected, reach jobs beyond the
catalog budget, or prove that a named test ran. No additional model call selects
jobs, and no hint or name grants execution/Requirement authority.

The native `read_revision_ci_facts` reader derives optional retrieval metadata
from its existing complete workflow and check lists. It requires GitHub.com's
official Actions App ID and slug, the exact head, a unique native matching
check-suite ID, a unique run ID, a same-repository run payload and a trusted
same-repository HTTPS Actions run/job details URL whose job ID equals the check
ID. A supplied HTML URL must agree. Only a first-attempt run can supply this tie:
it cannot inherit a check from an earlier attempt of the same run. A conflicting
explicit check attempt is rejected. Reruns retain fallback ordering because the
native check-list response does not identify their attempt; a suite alone cannot
prove the latest attempt. Missing, duplicate, foreign or inconsistent provenance
also retains fallback without new reads.

These ties live in `CIObservationSnapshot.retrieval_executions`, outside the
facts serialized for durable CI watch fingerprints and product gates. A change
in retrieval priority alone cannot wake ordinary review. The ordinary
check execution identity, conclusion, repair classification, fact equality and
representation used by gate-evidence equivalence remain unchanged. The metadata
does not enter the reviewer provider-fact gate projection. A same-head check name
or Actions URL alone never establishes an association or named-test success.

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

    INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_ci_review_evidence.py tests/test_adversarial_ci_evidence.py tests/test_effective_decision_pr_flow.py

The public-entry regression also checks exact initial prompt delivery, bounded
reads, scoped reuse, real fencing, changed attempts, and unavailable or deferred
reads without external requests. It retains INCONCLUSIVE review and no merge
despite successful native output.

The over-budget regression begins with raw native workflow/check response fields
and exercises the real reader, ordinary initial reviewer path and rendered prompt.
It covers five workflow shapes, a renamed generic path, excess jobs, foreign or
forged Apps, mismatched head/suite/URL/job identity, missing runs, duplicate or
ambiguous associations, reruns without attempt proof, missing evidence and
mid-download invalidation. It counts the two observation list reads plus at most
20 collector calls, without artifact reads or catalogs for unadmitted runs.
Separate checks use the supplied #6164 run/workflow/suite/job identities and
compare success, failure, skipped and pending gate results, fact identity,
repair decisions and feedback with retrieval metadata present and absent.
The fixtures establish bounded routing and gate neutrality, not a live API replay
or named-test/Requirement proof.

These tests execute the native collector through ordinary prompt assembly with
controlled provider data, including invalidation, attempt mismatch, a relevant
job at catalog position 22, large-log source tails and unavailable logs. This
feature does not change processing outcomes, retry origins, stage schemas or
dashboard decisions. Existing validation prompt capture retains the delivered
evidence and debug logs identify collection cycle, disposition and request
count; neither is a new success/merge event.
