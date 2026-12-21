# External product delivery and exact recovery

An ordinary closed-PR refresh can settle a matching external merge without
a retained approval. The implementation role, retained work association,
latest product verification inputs (including exact head and adopted artifact),
native PR and target branch must agree. The verdict is never promoted to PASS.
Missing revision evidence retains the bounded #3268 wait. A conflicting
approval, unresolved send, hold, reservation or different terminal decision
prevents this recovery. All open-PR review, CI and send checks still apply.

The result must be on the target and integrate the recorded head. A merge
commit must have that second parent. A linear squash needs the same tree.
For a divergent squash the two native comparisons must have complete matching
path, status and object identities below GitHub's 300-file limit. Later PR
activity or inconclusive evidence requires investigation. The terminal
receipt uses an `external-delivery:` evidence reference in the existing
verification ID field. It has no associated controller send or test verdict.

Concurrent recoveries in one worker serialize the first opening of the merge
operation database. Each recovery still checks the current operation under
its own SQLite transaction before recording delivery. A dry run does not
create a missing database.

## Recover one previously parked work item

Use the reviewed, deployed CLI under the worker's account and state directory.
Independently check the native PR, adoption and pre-delivery generation.
Run the following dry-run for Outliner #6217.

```sh
auto-coder management recover-external-delivery \
  --repo outliner-online/outliner --issue 6217 --pr 6227 \
  --head f8c9643d67a271267f297d949caa84317a4be22f \
  --result 78c8891510decf7dfe82614a198fd413b8410efb --target main \
  --expected-generation 3 \
  --expected-specification e0649a71c6e826a6588f22610cf26e8bf8b09a80
```

Check the proposed receipt and `recorded: false`. On a mismatch stop and
investigate. Append `--apply` to the identical command to commit the work
decision. Rerun without apply using the same original generation and append
`--dependent 6218 --dependent 6219 --dependent 6220` to read the terminal
receipt and direct dependent gates. Only request members with a direct edge.
Check for `already-delivered` and `recorded: true`. Eligibility is distinct
from a worker start. Check the worker's execution records separately.

The command never reopens or merges a PR, edits queue history, replays issues
or advances projection or cleanup. A competing ordinary delivery of the same
tuple converges on the same terminal decision. A failed dependent read can
be repeated without apply.
