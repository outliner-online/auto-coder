# Source test duration estimates

`Test Source for Runtime` plans its complete current pytest selection with
`scripts/plan_ci_shards.py` and the `source-required-v1` duration policy. The
immutable plan uses a 300-second estimated-work target and a twenty-eight-shard cap.
The retired fixed-four PR runner is no longer an execution path. The retained
`tests/data/pr-test-durations.json` snapshot and its
`tests/data/pr-test-durations.provenance.json` companion supply optional bootstrap
estimates and a diagnostic comparison with the former assignment strategy.

## Advisory bootstrap estimates

The planner collects the current source tests with `-m 'not opencode_live'` and
assigns every collected node exactly once. Duration history cannot add, remove,
or skip tests. For a current node, a matching native p95 measurement takes
precedence over an exact-node entry in the tracked snapshot. A node with neither
uses the largest known estimate from its current test file. A file with no known
estimate uses the workflow's one-second default.

Before using the snapshot, the planner verifies the SHA-256 digest, selector,
units and node count against its provenance, and checks that durations are
finite and nonnegative. Zero values receive a one-millisecond weight. A missing
or invalid snapshot is reported as unavailable and ignored; planning continues
with native history and the source fallback estimates. The plan records the
estimate provenance and snapshot status so the allocation can be inspected.

The historic snapshot approximates intervals between completed-test log
timestamps, including intervening fixture and reporting time. It remains
unchanged for the four-way comparison. The companion file records its source
run, job, revision, versions, selector, units, normalization and digest.

The source planner also reads an optional `source_supplement` in that companion.
Its `estimates_seconds` mapping can only add keys absent from the historic
snapshot. When present, the combined node count and SHA-256 must match the
merged mapping serialized as sorted, compact UTF-8 JSON with a final newline.
The plan binds this combined digest. Supplement entries receive
`snapshot_exact` provenance and zero native samples. Compatible exact-node
native P95 always wins, including in partial profiles. A corrupt combined
snapshot disables bootstrap estimates without changing collection or
discarding compatible native history. CI never rewrites the reviewed inputs.

## Management recovery cold starts

The first supplement uses [run 50589966081, attempt 1](https://github.com/outliner-online/auto-coder/actions/runs/50589966081)
on Ubuntu 24.04 with Python 3.12.16. For each of the 13 cases in
`test_management_recovery_integration.py` and the adjacent
`recovery_installed` case in `test_management_self_update_failures.py`,
sum the passing setup, call and teardown durations in the producing
`receipt.json` and round upward to whole milliseconds. The companion records
the jobs, artifact IDs, receipt hashes and resulting seconds. The adjacent
case uses the same fixture and took 98.62 seconds. Including it avoids
moving the bottleneck to an underestimated neighbor in the recorded plans.

For [#3325](https://github.com/outliner-online/auto-coder/issues/3325), the
planner replayed each recorded inventory with and without the supplement,
holding the 300-second target and 28-shard cap fixed. In both cold runs,
the original plan assigned all 13 cases to shard 16 with a total estimate
of 13 seconds. Their revised estimate is 588.244 seconds. Shard 16 now
gets nine and shard 17 gets four in both replays.

| Cold run | Collected nodes | Recovery seconds on busiest shard, original → replay | Largest whole-shard phase sum, original → replay |
| --- | ---: | ---: | ---: |
| [50589966081](https://github.com/outliner-online/auto-coder/actions/runs/50589966081) | 20,115 | 588.24 → 407.04 | 606.40 → 453.58 |
| [50590275386](https://github.com/outliner-online/auto-coder/actions/runs/50590275386) | 20,132 | 600.75 → 402.85 | 675.81 → 643.83 |

The first run supplied the estimates. The second used another revision.
These are assignment projections from measured phases in each run's original
receipts. Collection, reporting, runner setup, queue delays and changes in
fixture costs after repartitioning can affect elapsed CI time.

As a control, [50588462124](https://github.com/outliner-online/auto-coder/actions/runs/50588462124)
had the same tree, ordered inventory and profile as 50589966081. Its recorded
warm plan split the 13 cases 5/5/3. Materializing that run's timing batches
with `scripts/source_ci_runtime.py duration` yielded a separate partial profile
with 20,034 measured nodes. Replanning both cold inventories against this
compatible profile gave identical estimates and assignments with and without
the supplement. All 14 cases used native P95. This replay used the resulting
profile, distinct from the cache that originally selected the warm run's jobs.

To repeat the comparison, verify each archived plan with `verify_plan`, check
each shard's receipt digest against `qualification.json` and validate its
ordered native outcomes with `validate_receipt`. Call `build_plan` with the
verified context, profile and inventory, the source policy and both tracked
files. Compare against a copy of the companion without `source_supplement`.
Use no duration profile for the cold comparison and the same compatible
profile for both warm plans. Sum the original receipt phases by exact node ID
in each resulting shard. A focused CLI regression also checks missing, partial
and incompatible history in `tests/test_ci_shard_plan.py`.

## Comparison with the former four-way assignment

`scripts/source_ci_runtime.py report` uses
`src/auto_coder/source_ci_metrics.py` to reconstruct the former four-way
assignments on the same current inventory. When complete selected native receipts
are verified, the report compares both assignments using those current native
pytest phase measurements. This is an assignment comparison, not a second
execution of the retired workflow or a measured before/after speedup. Queue,
setup and actual workflow durations are reported separately when available.

Neither bootstrap estimates nor a successful comparison qualify source tests.
The required result comes from the complete planned execution and verified
evidence from each actual producing attempt in the sealed generation, as described in
[tested source references](tested-source-references.md).
