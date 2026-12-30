# Advance one registered specification PR while product processing is paused

Use the development version of `auto-coder` with the controller's existing
registered work state and normal repository-scoped credentials and reviewer
configuration. Verify the canonical product and specification repository names,
registered PR number, current native PR head, and held work generation for every
member of the registered group before invoking the command.

```sh
auto-coder management advance-specification \
  --repo org/product --spec-repo org/specifications --pr 89 \
  --expected-head "$FULL_PR_HEAD" --expected-generation 6300=2
```

For grouped work, repeat `--expected-generation ISSUE=GENERATION` once per
registered member. The repository pair, PR role, member set and generations
must match retained controller state. The supplied head must match the fresh
native observation throughout review and authorization. The same PR has one
progression pass at a time in the shared controller state, including periodic
progression. Reviews of different groups in the same tracking family also take
turns. These guards use the same physical controller state across checkouts and
runtime cache directories. All controllers for the destination must run the
updated build and share that state. Pause older controllers before using the
command.

One call runs one ordinary registered specification pass. The independent
review may publish findings, follow its normal repair path for the selected
PR, or leave an owner decision pending. The normal controller verifies the
pertinent family graph, dependency evidence, Git refs, review, and applicable
checks before a head-conditional merge. Adoption requires attributable native
integration and verified member files. The native send claims the exact
destination branch in the same durable transaction as its work claim. Another
PR with an unsettled claim on that branch defers, including a cleanup PR. After
claiming, the sender reads back the reviewed PR head and base before sending.
The command starts no intake, drafting
loop, product dispatcher, recovery sweep, or display projection. Verify that
the ordinary workers are paused separately if other processing must stay paused.

The command writes a JSON report. Exit `0` means `adopted` or `already-adopted`
and reports the integration SHA in `adopted_commit`. An exact replay can report
`already-adopted` while the members still name that adoption at the immediate
successor generations. Exit `3` reports a workflow outcome such as `pending`,
`blocked`, `decision_required`, `deferred`, or `repaired` without an adoption.
Exit `2` is invalid CLI syntax. Exit `1` indicates the request or current
evidence could not be accepted, such as a mismatched role, stale generation, or
changed head.

After interruption or an unresolved send, use the original inputs to reconcile
that exact operation. A possibly delivered send stays held until native evidence
settles it. If normal repair changed the PR head, inspect the new head before
submitting another request. A merge alone cannot release implementation.
Adoption makes the specification available to the ordinary product workflow
when an operator separately resumes it.

See [managed family submission](managed-family-submission.md),
[adoption ordering](adopted-specification-ordering.md), and
[merge attribution](specification-merge-attribution.md).
