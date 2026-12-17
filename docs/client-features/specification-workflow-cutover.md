# Switching an installation to specification PRs

A product Issue records a fixed Objective, optional context and coordination metadata.
Its approved implementation contract lives at `changes/<product Issue number>.md` in a separate specification repository.
The product PR and the Issue status link to the specification PR and to the file at its adoption commit.
The specification repository can therefore remove adopted artifacts from its working branch after delivery without breaking the historical links.

## Prepare the repository pair

1. Identify the product repository and its configured target branch. Through the usual GitHub organization and installation setup, create or select a separate specification repository, initialize its target branch and grant the installation access. Configure the existing controller/writer and independent review credentials for their normal roles in both repositories. The controller needs access to native Issue relationships in the product repository and to publish specification branches and PRs in the specification repository. The reviewer needs the access used by the installation to observe and review the corresponding PRs. Keep the two identities independent wherever the repository's approval policy requires it.
2. Set the repository-scoped `config.toml` for the product installation. The example below selects the verified default branch of the specification repository. Set `target_branch` explicitly for a different existing branch.

   ```toml
   [specification]
   repository = "example/product-specifications"
   # target_branch = "planning"
   ```

3. Confirm the product repository, both canonical native IDs, both branch names and installation access. An empty setting, inaccessible repository, unknown target branch, same-repository alias, or conflicting ownership of the specification repository defers new work. Correct the pairing or installation access and retry the original request. Existing work retains its recorded pair. Keep application test, release and branch-protection configuration on the product repository.

## Finish the bootstrap family and switch writers

Carry out the switch separately for each installation and product queue. Record the running controller revision or image digest and the work/state directory associated with it.

1. Keep the **pre-cutover controller pinned** while the bootstrap family completes under its original Issue format. Confirm the final child's implementation PR has merged, each child is completed and the tracking parent is closed. The merge of the last PR alone does not confirm parent closure.
2. Inventory open Issue jobs, claimed slots, pending review/publication work, outstanding provider sessions, open product PRs and any unconfirmed native send in that installation. Match each to its durable attempt and native GitHub result. With the pinned controller, drain accepted work or record an explicit owner disposition. Reconcile operations with unknown outcomes before allowing a different writer to take responsibility. Preserve databases, comments, historical Issue bodies and Git history.
3. Stop the old controller, workers, webhook consumers and release-maintenance writer for that queue. Verify provider jobs can no longer make a late publication under the old installation. Keep the old revision and retained records available for read-only investigation.
4. Start one controller on the cutover revision with the same product identity, the prepared distinct specification repository and retained state. Verify ordinary observations, then submit a new, deliberately selected intent-only Issue. An old readiness label, pending review, correction request, or Issue-body REQ does not constitute a new submission. To reconsider an existing qualified Issue, an owner can explicitly submit its fixed Objective.

   ```sh
   auto-coder management submit-work --repo example/product --issue 17 --request-id operator-17
   ```

   Record the plan ID, selected members, group status and qualified specification PR. Repeating the same operation after an interruption should recover the same registered work. For a family, establish the native direct children first. The command above also requires matching native prerequisite edges. Alternatively, an authorized owner can submit a new family by applying `review-ready` to the tracking root. Auto-Coder validates the child declarations, synchronizes the native dependencies and verifies them before drafting. A grouped PR holds one file per implementation member. A tracking root has no implementation file or product PR.

5. Inspect the registered specification PR, its fixed Objective and explicit, stable REQs. Review or correct the specification there. Verify that the adopted revision identifies the merged specification commit and path, and that the product PR carries both immutable navigation and that adoption. The product branch should contain the lasting implementation, tests and documentation.
6. Observe the terminal product result and the separate cleanup PR in the recorded specification repository. A product PR requires verified native integration. If the product already meets every REQ, completion needs per-REQ evidence against the exact current product target commit. This path has no empty commit or product PR. Delivery can release a dependent child while cleanup is pending. The Issue records the terminal result and cleanup status. After cleanup verify that the adopted file is still readable at its original commit.

If an operation is deferred, retain its reason and existing identifiers. Before any rollback, stop the new writer and inventory its newly recorded adoptions, open PRs and ambiguous native operations. An older controller cannot safely inherit those records as an old-format authorization. Resume only with a single owner for every operation and a known compatible revision.

## Authoring and independently admitted PRs

Use the repository's current [decomposition and specification preflight](../prompts/auto-coder-issue-decomposition-preflight-prompt.revised.md).
Check the version of any separately installed or uploaded project prompt and replace that copy through its owner. A repository update does not replace a ChatGPT project attachment.
An independently admitted external or supported dependency-bot PR retains its own entry and review rules. A link to a product Issue can provide context. The registered native product PR role identifies managed implementation work.

See [repository-pair binding](dedicated-specification-repository-bindings.md) and [family submission and grouping](managed-family-submission.md) for configuration scope, retry identity and membership amendments.
