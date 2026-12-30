# Settlement of a managed work Issue

The controller records product delivery when the work's ordered decision confirms the qualified product PR integration or a verified no-change result. A no-change result identifies the exact product target commit and the adopted specification. The controller rechecks that target and its complete per-requirement verification at the decision boundary. No implementation PR is created for this case.

The original product Issue receives one controller-owned status comment. It identifies the product integration or no-change commit, lists historical specification and amendment PRs with immutable file links, and reports the independent planning-repository cleanup. For a previously adopted file, this includes the cleanup PR and its verified integration when available. The status may show verified delivery while cleanup or Issue publication is still pending. An accepted cancellation includes its reason. A cancellation before adoption can settle without creating a planning PR.

After positive cleanup the controller closes the work Issue as completed for delivery or not planned for cancellation. A product PR may already have closed the Issue. The controller resumes pending cleanup and comment publication even when the Issue is absent from the open-Issue list. A lost write response is matched against the exact original Issue and controller comment. An unclear outcome remains pending.

## Operator dispositions

Cancel a managed Issue using its recorded product repository, a stable request ID and a reason. Reuse that ID when retrying the same decision.

```sh
auto-coder management cancel-work --repo example/application --issue 17 \
  --request-id withdraw-17 --reason "The owner withdrew this change"
```

An unresolved product merge or formal specification change must finish reconciliation before an incompatible decision can take effect. A closed Issue, an abandoned PR and removal of a specification file each leave the original ordered decision intact.

### Cancelling a published initial specification

For a standalone submission with a registered initial specification PR, an
authorized local operator can explicitly withdraw that PR's workflow role and
cancel the work in one ordered decision. Supply all three additional options
shown below. The operator attests to independently verified owner approval.
The controller records the reference locally and does not authenticate its
contents. The reason is public. Keep credentials out of both fields.

The command checks both recorded repositories, the original native Issue,
standalone plan, publication source, PR role and claim, exact head and merge
routes. A passing decision, authorization, possible send or native integration
goes through specification reconciliation and stops this cancellation.
Preserve the hold while evidence remains uncertain. Never retry without the
withdrawal options to bypass a refusal. Grouped work, children, amendments,
adopted contracts and product finalizations are outside this operation.
Ordinary review corrections stay on the same PR.

The decision preserves the proposal, review history, head and approval
reference. It retires the local role without closing, merging or deleting
anything in the specification repository. The existing settlement path can
publish the status and close the original product Issue as not planned.
Retry the identical request after an interruption, including a pending role
release or projection. A committed cancellation survives those failures.

#### Development verification for Outliner #6302

From this checkout with its Python 3.12 environment, use the source entry
point below. Help is safe to inspect in isolation. The subsequent disposition
commands **write controller state and can update the original product Issue**.
Only run them after independent approval, with the authorized installation's
existing home, runtime locks and scoped controller access. Confirm one writer,
no concurrent external merge, the current plan and the exact native head.
Stop on a discrepancy, unavailable authority or pending reconciliation.

```sh
dev() { PYTHONPATH="$PWD/src" .venv/bin/python -m auto_coder.cli management "$@"; }
dev cancel-work --help
PRODUCT=outliner-online/outliner
HEAD_SHA=3003247cb8ca62410fbe44c763f31bb923898797
dev cancel-work --repo "$PRODUCT" --issue 6302 --request-id cancel-6302-spec-90 \
  --withdraw-spec-pr 90 --expected-head "$HEAD_SHA" \
  --owner-evidence "${APPROVAL_REFERENCE:?independently verified owner reference required}" \
  --reason "Owner replaced this standalone work with a separate tracking family"
```

Expect `cancelled`, the same terminal request ID, PR 90, the exact head and
no product delivery. Independently reopen the authorities in a new process.

```sh
PYTHONPATH="$PWD/src" .venv/bin/python - "$PRODUCT" "$HEAD_SHA" "$APPROVAL_REFERENCE" <<'PY'
import sys
from auto_coder.specification_work_state import InitialWithdrawal, WorkStateStore
from auto_coder.workflow_pr_binding import WorkflowPrBindingRepository
repo, head, approval = sys.argv[1:]
store = WorkStateStore(existing=True)
work = store.work(repo, 6302)
assert work.terminal and work.terminal.kind == "cancelled"
assert work.terminal.request_id == "cancel-6302-spec-90"
assert not (work.hold or work.reservation or work.adopted or store.history(repo, 6302))
key, receipt = store.initial_withdrawal(work.terminal.request_id)
assert receipt == InitialWithdrawal(90, head, approval)
op = store.specification(key)
assert op.state == "withdrawn" and op.binding.members == (6302,)
assert op.binding.repository == "outliner-online/outliner-spec" and op.binding.pr_number == 90
assert not store.possible_spec_merge(key)
role = WorkflowPrBindingRepository(op.binding.repository).get_by_pr(90).binding
assert role.binding_id == key and role.state == "withdrawn"
print(work.terminal, receipt, store.successor_urls(repo, 6302))
PY
```

Verify the original Issue's controller comment and closure independently of
the local decision. Confirm #90 remains unmerged at the same head. After
selecting an independently approved fresh open tracking parent, register it
once and rerun the readback above to check the successor URL.

```sh
dev register-successor --repo "$PRODUCT" --prior 6302 \
  --issue "${SUCCESSOR:?approved new Issue number required}" --request-id "successor-6302-$SUCCESSOR"
```

Registration alone starts no implementation. The untouched successor can
coordinate a [normal family submission](managed-family-submission.md).
Only its children receive specification files, review and adoption.

### Other successor registrations

To reintroduce previously terminal work, create a separate product Issue, then register it as a successor. The controller preserves the original Issue, prior specification history and delivery receipt. The successor has its own work identity and must obtain its own approved specification.

```sh
auto-coder management register-successor --repo example/application --prior 17 \
  --issue 38 --request-id successor-17-38
```

The original Issue's status links the registered successor. A later manual reopen, product revert or restoration of the old specification does not start another implementation for the original work. A restored artifact is reported as a cleanup discrepancy. Family consumers can read verified product delivery, planning cleanup and the public Issue projection independently. A cancelled child contributes no successful product delivery.
