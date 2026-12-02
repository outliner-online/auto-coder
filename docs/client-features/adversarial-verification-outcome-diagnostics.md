# Adversarial verification outcome diagnostics

Ordinary adversarial validation keeps controller-observed verification execution
facts separate from the reviewer's semantic decision. Repository-native tests and
temporary programs retain a metadata-only execution receipt through response
replacement and reviewer failure. The published review and processing trace show
the verification kind and identity, whether the process started and completed,
its exit status and process outcome, and the stage that prevented a final decision.
Raw program source and unbounded process or provider output are not published.

| Observed outcome | Diagnostic stage | Semantic effect |
| --- | --- | --- |
| Invalid or refused request/target | protocol or target selection | Non-passing; no process launch or implementation finding is inferred. |
| Missing configured runtime or policy | capability | Non-passing; no implementation finding or regression gap is fabricated. |
| CI/log retrieval unavailable | evidence retrieval | Available independent evidence remains intact, but undecidable correctness cannot pass. |
| Process could not start | execution | The receipt records the observed startup failure; it is not a failed test. |
| Timeout or interruption | execution | The receipt records the observed incomplete outcome and exit status. |
| Normal completion, including nonzero exit | execution completed | Output and the real exit status are supplied to semantic adjudication; the exit alone does not authorize correction. |
| Source or revision fence rejects the receipt | evidence rejection | The execution facts remain visible, but the rejected evidence cannot authorize PASS or clear prior findings. |
| Reviewer transport or response fails after completion | adjudication | The result remains non-passing, retains the completed receipt, and does not rerun the check. |

Existing saved-result applicability, retry policy, Strong review, independent CI,
and merge gates are unchanged. A successful focused verification is evidence for
the reviewer, not proof of exhaustive Requirement coverage.

Run the focused regressions with:

```bash
INSIDE_TARGET_EXECUTION=true bash scripts/test.sh --ci-tests-only tests/test_adversarial_dynamic_followup.py tests/test_verification_probes.py tests/test_validation_runners.py
```

