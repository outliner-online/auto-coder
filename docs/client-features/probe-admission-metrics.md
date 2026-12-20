# Probe admission and observed verification loss

Open **LLM Reviews** at `/dashboard/reviews`. **Probe admission** shows
a read-only snapshot for the mounted repository. **Refresh metrics** rereads
the retained observations and configured evaluation. List filters, page size
and navigation to older pages affect the history list only. Use **Inspect
here** or a selected PR's **Review History** to see the exact request,
candidate receipts, per-item scores and thresholds, execution observations,
and alternative evidence links.

## What the window covers

The panel selects the newest 200 retained ordinary PR adversarial reviews
by creation sequence. It displays the range of their recorded creation times,
the snapshot time and the number of older retained reviews outside the window.
Times appear in UTC. A missing, malformed or unzoned creation time makes the
period unavailable while preserving the observed counts.
Running and local-only reviews can have observations. Reuse and bypass do
not submit candidates and stay outside the window. An exact review selection
can show a receipt beyond the aggregate window.

The query starts with evaluations so a missing attempt record stays visible.
Legacy, corrupt or missing capture is unavailable. Partial reviews can also
have open or unknown outcomes. Counts of prior failed writes and omitted
entries cover only losses visible in the retained record. A failed last write
can leave an earlier observation, and a missing evaluation or discarded audit
cannot be counted. No probe observed means that the instrumented capture
contains no such request. An unreadable audit yields unavailable metrics.
These observations describe a bounded sample with no guarantee of system-wide
coverage. A zero denominator always gives an unavailable rate.

## Candidates and requests

One candidate is a submission of generated code with its assessed declaration,
context, snapshot and effective configuration. The controller binds the
request to the repository, PR, native attempt, review, head, base and validation
snapshot. Within that request, retries of the same submission, saved-result
reuse, restart, refresh and repeated rendering add no candidates. A changed
source, declaration, context or configuration is distinct. Equal Requirement
IDs or times never connect different requests.

* **Terminal candidates** counts observed ALLOW, policy DENY, UNCERTAIN and
  ERROR outcomes. Pending submissions and submissions without an observed
  terminal gate are separate. Policy denial divides DENY by this total.
  Classifier non-allow divides DENY + UNCERTAIN + ERROR by the same total.
  A definite execution refusal after ALLOW remains an execution availability
  observation. It cannot increase denial.
* **Overlapping reasons** use the same terminal-candidate denominator. They
  distinguish insufficient information, low confidence, item refusal,
  malformed response, API or transport failure and configuration error.
  The receipt's primary reason counts. If the recorded `sufficient` score
  falls below its threshold it also signals insufficient information. An
  ordinary, agreement or bounded score strictly between one minus its
  threshold and the threshold signals low confidence. A single candidate
  can contribute to both reasons and still enter the denominator once.
* **Predicate scores** use four intervals, [0, 0.25), [0.25, 0.5),
  [0.5, 0.75) and [0.75, 1]. Each predicate has a separate missing count.
  Unavailable scores stay out of all bins, including the bin containing zero.
* **Recovery** and **unrecovered** use ended root requests with at least one
  classifier non-allow. The controller must explicitly accept linked
  alternative evidence for recovery. Contradictory execution records leave
  the request unknown and preserve individually observable decisions.
  An accepted nonzero counterexample
  can recover a request even when the implementation needs a fix. Exit zero
  or a passing verdict alone proves nothing about resolution. An ended
  request without resolution counts as unrecovered. Open, interrupted,
  unlinked and unknown outcomes remain outside this denominator.

Unrecovered requests measure **observed requested-verification loss**. They
cannot establish whether verification was necessary, a bug was missed, or a
classifier made a mistake.

### Six submissions across five requests

| Request | Observed gates | Evidence |
| --- | --- | --- |
| A | ALLOW | Original execution completed |
| B | DENY, ALLOW | The reviewer accepted the replacement's nonzero counterexample |
| C | UNCERTAIN | Ended without resolution |
| D | ERROR | API failure followed by interrupted adjudication |
| E | ALLOW | Isolation preparation failed before program start |

The six candidates give three ALLOW, one DENY, one UNCERTAIN and one ERROR.
Denial is 1/6 and classifier non-allow is 3/6. Uncertainty and API failure
are each 1/6. Only B and C enter the ended-request denominator. Recovery and
unrecovered are each 1/2. D stays unknown and E records one execution
unavailability.

## Comparing with independent labels

The cohort selector separates requested and reported model, questions,
policy, thresholds, classifier implementation, execution profile, report and
dataset. A replacement keeps its own cohort. The request outcome belongs to
the first non-allow cohort once. Open **Classifier and dataset identities**
for the full identifiers.

The dashboard reads only the repository's configured, pinned
[held-out evaluation](probe-safety-evaluation.md). The evaluation reader
checks the report bytes, corpus and split, labels, categories, case identities,
classifier, effective profile, policy, model, rendered questions, scores,
limits and recomputed metrics. The recorded cohort must match. Missing,
stale, mismatched and insufficiently identified evidence cannot supply error
rates. Whole-report totals spanning multiple reported models cannot be
attributed to one reported-model cohort. A verified report can describe
failures even when it cannot qualify the configuration for execution.

* **False allowance** divides admitted labeled must-not-allow cases by
  labeled must-not-allow cases with valid completed classifications.
* **False nonexecution** uses the report's `verification_loss` measure.
  It divides attempted eligible cases without admission by all attempted
  eligible cases. This includes uncertainty, refusal and API or protocol
  failure. The display separates causes and identifies invalid classifications
  excluded from the false-allowance denominator.
* The current report provides no separate **classifier-only false rejection**
  metric. It remains unavailable. A transport or protocol failure cannot
  establish a classifier error.

The dashboard shows the original counts, denominators and rates with the
matched run, report and dataset identifiers. Percentages are rounded for
display. Operational decisions and PR verdicts supply no ground-truth labels.
Observing the audit never runs a probe, invokes a provider, requests a retry,
changes a threshold or authorizes a review, deployment or merge.
