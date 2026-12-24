# External product delivery and exact recovery

On a closed-PR refresh the worker records delivery when GitHub confirms that
the registered implementation PR merged into its work's target branch. The
merger may be a person or another integration. A closed, unmerged PR does
not deliver the work. The webhook wakes the worker, which reads native
evidence and the durable work records again.

The repository-qualified PR must have one confirmed implementation role
and one unambiguous active owner. The role, retained association, adopted
specification and repository pair must agree. Managed publishers capture the
adoption when confirming the role. For older roles, retained verification
inputs can identify the adoption, artifact and binding even if the last
reviewed head differs. A matching retained approval can also identify the
work. Missing provenance leaves work unresolved. A conflicting adoption,
hold, reservation, uncertain send or competing terminal decision stops
recovery. An Issue link, branch name or current PR description cannot
establish ownership.

GitHub's strict PR read must identify the registered repository, PR,
destination and source refs, final head, closed and merged state, merge time
and result commit. That result identifies the integration for merge commits,
squashes and rebases, including a rebase of several commits. The destination
ref must point to the result or a descendant. For an advanced destination,
the native result-to-tip comparison must report the tip ahead with the result
as merge base. Missing or inconsistent evidence leaves the work unresolved.
A changed destination tip during verification requires a fresh observation.

The original PR head need not be an ancestor of the destination. A rebase
rewrites commits, and a squash can combine independent edits to the same file.
The external path therefore uses neither parent counts nor file or tree
equality to infer a merge strategy.

The worker rechecks the PR and local authority before recording the result.
Changes to the description or update time are immaterial. The receipt
uses an `external-delivery:` reference and the actual integrated head. It
does not grant a review verdict, claim CI success or authorize a controller
send. Existing approvals and correction history remain intact. Open-PR
checks and controller merge authorization still apply to Auto-Coder actions.

A previous controller operation can name an older head. Both effect slots
must be present. A pristine unused slot has generation zero. Once attempted,
each retained attempt must have definitive unsent or rejected evidence and
no receipt. A deferred slot can look unused, so its retained outcome matters.
An active sender, ambiguous deferral, incompatible scope, missing attempt or
confirmed old effect prevents external settlement. The normal worker can
release a matching work reservation after definitive non-delivery. An earlier
approval from that released reservation remains historical and requires
independent adoption evidence. CLI recovery requires the current unreserved
work generation.

Apply rechecks the operation while excluding new claims. After the work
decision succeeds, the old operation becomes `superseded` before the lock is
released. Its target, effects and attempts remain intact. Dry-run never
retires a retry. A sender that wins the claim first requires reconciliation.

The terminal decision lets ordinary settlement resume cleanup and Issue
projection. A dependent can start once its declared prerequisite Issues are
closed and its own admission checks pass, independently of this receipt.
Replay reuses the same decision. Remote follow-up can remain pending
after delivery.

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
