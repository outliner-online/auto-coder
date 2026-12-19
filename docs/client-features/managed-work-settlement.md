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

To reintroduce previously terminal work, create a separate product Issue, then register it as a successor. The controller preserves the original Issue, prior specification history and delivery receipt. The successor has its own work identity and must obtain its own approved specification.

```sh
auto-coder management register-successor --repo example/application --prior 17 \
  --issue 38 --request-id successor-17-38
```

The original Issue's status links the registered successor. A later manual reopen, product revert or restoration of the old specification does not start another implementation for the original work. A restored artifact is reported as a cleanup discrepancy. Family consumers can read verified product delivery, planning cleanup and the public Issue projection independently. A cancelled child contributes no successful product delivery.
