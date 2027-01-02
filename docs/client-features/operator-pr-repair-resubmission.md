# Resubmit a PR CI repair to a selected backend

Use an explicit single-PR retry to select the editor for that submission. Run
the command with the repository's development controller environment and
worker state.

```bash
auto-coder --force process-issues --repo example/project \
  --only https://github.com/example/project/pull/123 \
  --retry --repair-backend codex-opensandbox \
  --result-file ./pr-123-repair.json
```

The command accepts the normal merge and webhook defaults. It runs one repair
through `--only` and exits after recording the result. It leaves polling and
webhook ingress with the existing daemon. The resulting head goes back through
ordinary CI, review and merge processing. The `--no-auto-merge` option remains
available. The separate `--review-without-merge` option keeps its existing
requirements.

While the daemon holds the patrol checkout's lifetime lock, use an independent
checkout of the same repository with its own Git common directory. Use the
same development controller identity, configured broker and durable worker
state. Any `AUTO_CODER_WORKSPACE_ROOT` setting must identify the operator
checkout for that invocation. The
[repository lifetime lock](lock-mechanism.md#linux-repository-lifetime-lock)
also applies to `--force`.

`--repair-backend` accepts enabled synchronous PR editing backends and
`codex-opensandbox`, including configured aliases. The worker pins the resolved
type when admitting the job. The repository's automatic backend policy and
previous submissions retain their own backend selections. The separate
[retained-session follow-up](opensandbox-issue-implementation.md#operator-follow-up-in-the-retained-pr-session)
accepts instructions for an existing Issue-backed OpenSandbox session.

The submission requires an open, controller-repairable PR in the selected
repository and complete terminal failure evidence for its current head. The
usual owner, adoption, automation and competing repair checks apply. A running
or unsettled edit retains its claim until reconciled. The controller captures
the current head, base and CI failure identities and rechecks them before
execution. The shared PR publisher uses the configured Controller App and Git
identity, verifies the repair artifact and may update
only the admitted PR's branch using its conditional push and native readback.

## OpenSandbox provisioning

Use a development worker and the matching [continuous broker and host
integration](opensandbox-continuous.md) for the product repository. Update the
worker and broker together so both support PR-specific requests and receipts.
The worker needs the configured socket, broker UID, pinned image digest and matching
lease settings. The broker needs the authenticated lifecycle service, native
Codex controller and image, per-assignment network proofs, resource capacity
and pinned repair acceptance profile. Prepared dependency stock applies when
configured.

The first OpenSandbox resubmission boots a fresh sibling with the admitted PR
head and starts one new native thread. A later explicit OpenSandbox repair for
new CI failures can continue the PR's published session. The broker applies
the repair acceptance profile and returns changes over the authenticated
sparse artifact handoff. The job requires a
verified start frame before accepting a result. No Issue publication record
or original OpenSandbox job is required. The broker retains a PR-specific
binding for the paused sandbox. Broker recovery validates the original native
assignment and its host receipts. If the final receipt is lost, the worker can
read back the acknowledged, paused turn using its exact execution identity.
A verified branch publication enables continuation. An acknowledged retained
turn with no publishable correction contributes a same-head receipt to that
session's ordered history. A `NO_CHANGE` reply accompanied by edits fails
the job and retains the tentative delta as diagnostic evidence.
A fresh terminal turn releases its PR reservation after acknowledgment and
verified pause. An explicit startup refusal can also release the reservation
after verified pause and retains its diagnostic. An ambiguous handoff keeps
the reservation fenced. A later submission can start a fresh sibling once
the reservation is released. If the startup refusal frame is lost, the
worker reads back the recorded refusal and pause status by its exact job,
incarnation, source, image and admission digest. A pending refusal retains
the same identity for authenticated readback during later merge cleanup.

Confirmed native merge can authorize cleanup at the exact head of a retained
publication or the admitted head of a retired sibling. A retired sibling
or retained PR session also qualifies when authenticated shared publications
link its applicable head to the confirmed merged head of the same PR and
branch. The link can include synchronous and ordinary Issue-backed repairs.

The result file distinguishes the configured selection from verified editing
invocations, including editors that return `NO_CHANGE` or `CANNOT_FIX`.
Confirm `editing_invocations[].backend_type == "codex-opensandbox"`
for an OpenSandbox turn and match the repair receipt to the PR and input
head. Synchronous execution records the alias, type and model from the
manager that ran the editor. Client construction and execution evidence
use the selected factory's configuration snapshot. An applied repair
includes the resulting head after native branch readback. The CLI reports
the target as deferred while independent validation of that head is pending.
