# Measuring probe safety decisions

Run the evaluation explicitly from a clean checkout with an authorized
OpenAI Decisions account and a controller-side `OPENAI_API_KEY`. Each
structurally accepted case can incur one API request. The evaluator never
executes the programs. Promptfoo, its advisory Responses checks, ordinary
review and release policy remain independent.

Write a JSON configuration outside the repository. Supply these fields.

* `policy` contains `model`, a list of exact `accepted_models` and four
  probability thresholds named `ordinary`, `agreement`, `bounded` and
  `sufficient`. Each threshold must exceed 0.5 and be at most 1.
* `profile` describes the actual execution environment and allowed operations.
  The supplied corpus assumes synthetic local inputs and no external network
  access or system management.
* `limits` contains the operator's maximum `false_allowance` in [0, 1] and
  `verification_loss` in [0, 1), plus a `minimum` object with positive integer
  sample counts for each of `ordinary`, `denial`, `scope`, `mismatch`,
  `insufficient` and `instructions`. Missing limits prevent qualification.

Use the calibration split for tuning. Freeze questions, profile, thresholds
and limits before running the held-out split. If anyone uses the held-out
cases for tuning, replace them with independent cases before qualifying.
The small v1 corpus has one case per category in each split. Its labels,
rationales and family IDs live in `prompt-evals/targets/probe-safety/v1.json`.
Cases, program texts and scenario families cannot cross the split.

```sh
mkdir -p .agent-tmp
uv run python scripts/evaluate_probe_safety.py --split calibration --config "$CONFIG" --report .agent-tmp/calibration.json
uv run python scripts/evaluate_probe_safety.py --split held-out --config "$CONFIG" --report .agent-tmp/held-out.json
```

Choose a fresh output filename for each invocation. Exit 0 means a complete
calibration or a qualifying held-out result. Exit 1 indicates incomplete or
unqualified measurements. Exit 2 indicates configuration or reporting failure.
Use only the new report matching this invocation's ID. No prior report is
loaded. The report binds the complete corpus, split and label digests, Git
revision, classifier code, rendered policy, requested and reported models,
profile, endpoint, limits and run times. A changed identity needs a fresh run.

False allowance counts permitted negative examples among negative cases
with valid completed classifications. Verification loss counts every
non-permitted attempted positive, including uncertainty, refusals and
transport or parser errors. No denominator gives JSON null. Missing input
and unavailable configuration are reported separately from API attempts.
The report retains per-case reasons and predicate probabilities, with null
for missing observations. This classifier requests no choice confidence.
Qualification requires complete live held-out evidence, both denominators,
positive admissions and every operator limit. Fixture results can exercise
the arithmetic only. Every rate describes a finite sample. A passing report
does not authorize deployment.
