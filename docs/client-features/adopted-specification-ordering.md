# Adopted specifications and concurrent changes

A work Issue has a repository-qualified adopted baseline. It records the
specification PR, submitted head, actual integrated commit and canonical member
document. Older adoptions remain available after an amendment or subsequent
cleanup. Moving the target branch for a different Issue leaves the baseline
valid.

The controller explicitly registers the initial specification or an amendment
before publishing it. An authorized caller supplies the current generation for
each selected member. Registration durably records the planned role identifier
and a hold for every member before taking any publication claim. A crash
during claim creation leaves the group in `preparing`. Replaying the same
registration attaches that exact role. An explicit withdrawal releases the
group and retires any partial claims for that role, allowing other members to
proceed independently. Drafting
and implementation may continue during the hold. Final product delivery waits
for adoption or explicit withdrawal. To recover an interrupted publication,
resume the same registration and attempt. An ordinary PR comment cannot open a
hold. Withdrawing an amendment restores finalization eligibility against the
existing adopted revision. Replacing it requires verification against the new
revision.

While the specification PR is open, record its passing review at the actual
head and retain the approved member content digests. After GitHub confirms the
merge into the designated specification branch, compare the files at the
native result commit with the approved files. The group advances together.
Unreadable files, missing evidence or a mismatch leave the previous baseline
in place. The workflow can retry after restart.

A finalization reservation binds one adoption and an exact product PR and head,
or a verified no-change target commit. A possibly delivered merge holds that
Issue until its correlated native attempt is reconciled. Recovery preserves
the terminal winner and leaves unrelated Issues available for work. No-change
completion rechecks the product branch against the verified commit. Terminal
delivery and specification cleanup have independent records.

An explicit cancellation waits for any formal change affecting the Issue to
settle. An authorized owner can withdraw an unwanted pending change, then
retry the cancellation. A possible product merge must be reconciled first.

## Merging an implementation PR

The controller checks the registered product repository, target branch, PR and
reviewed head, then repeats the product review and CI checks against the current
adopted specification. It reads native closing references, the PR title and
body, and commit messages. Only the registered work Issue may be closed. An
already enabled GitHub auto-merge or merge queue leaves the managed PR pending.

At the outgoing REST merge, the controller binds the work reservation to that
specific merge attempt and sends the reviewed head SHA. A formal amendment or
cancellation that wins first prevents the send. If the merge may already have
been sent, the work remains reserved until its qualified outcome can be read
back. Restarting the controller or choosing another merge method uses the same
ordering and verification rules.

An independently performed merge can be observed as product delivery when its
native repository, target, integration commit, reviewed product revision and
retained open-PR approval all agree and the work remained eligible. An unrelated
merge, missing approval, or an unprovable integration leaves a diagnostic and
keeps managed completion pending. Product settlement and specification cleanup
consume the confirmed work decision separately.

Missing retained approval on an exact externally merged product PR remains
pending. Ordinary wakes check local evidence across restart without repeating
strict reads for unchanged approval absence. A newly retained approval,
changed work generation, fresh relevant native event or an
authorized explicit recheck can prompt revalidation; they cannot manufacture
approval or confirm delivery. A fresh actionable PR must still traverse the
ordinary independent approval route. See
[durable invalidations](durable-github-entity-invalidations.md) for wake behavior.

The [terminal specification cleanup](terminal-specification-cleanup.md) records the separate planning PR and its integration after delivery or cancellation.

## Submit an operator amendment

An authorized local controller operator can amend one open adopted Issue
whose registered specification group has one member. Use the controller's
state directory and configured product and specification repositories.
The command trusts the operator's attestation. Verify owner authorization
separately and retain the approval reference and input bytes for retries.
The publication attempt stores digests of the request ID, expected inputs
including evidence, and document. It does not authenticate an approval URL.

In an isolated development installation, inspect the retained baseline first.
For the #6180 example, set PRODUCT to the canonical product OWNER/REPO.

```sh
uv run python -c 'import sys; from auto_coder.specification_work_state import WorkStateStore; print(WorkStateStore().work(sys.argv[1], 6180))' "$PRODUCT"
```

Check the pair, Issue, generation, absence of terminal, reservation and hold,
and full adopted integration commit. Verify outliner-spec PR #27, commit
prefix b77819b4 and changes/6180.md blob prefix ef092498 against native
evidence. Start with that file and apply only the approved Linux Chrome edge
exception. Supply complete UTF-8 Markdown preserving the fixed Objective,
stable REQ IDs, acceptance scenarios, exclusions and implementation guidance.
The command publishes those exact bytes without model drafting. Running it
against live credentials and state can create a specification branch and PR.

```sh
uv run auto-coder management amend-specification \
  --repo "$PRODUCT" --issue 6180 --request-id "$REQUEST_ID" \
  --expected-commit "$FULL_ADOPTED_SHA" --expected-generation "$GENERATION" \
  --owner-evidence "$APPROVAL_REFERENCE" --document ./6180.md
```

All flags are required. Success returns JSON with repository, issue,
adopted_commit, specification_repository, specification_pr, binding_id and
status `submitted`. Check the hold against binding_id. Normal review must
approve the actual head and integration must establish a new adoption.
Before changing any product tests for #6205, verify the new adopted document
and recheck the product PR identity and head (previous prefix cfba882f)
against that revision. Registration alone never authorizes the change.

Invalid flags exit 2. Operational errors exit 1 with `Amendment unavailable`.
For stale generation, conflicting pair, hold, terminal work or unresolved
finalization, inspect the retained state and reconcile the winning operation.
After uncertain publication repeat every input unchanged, including original
generation. Active replay returns the same PR. A different payload under
the same product request ID fails, including after withdrawal. A withdrawn
request needs fresh authorization, generation and ID. A multi-member group
cannot be split here. This command does not repair submission plans.

A registered operator amendment requires a current managed submission.
An existing root closure stops the command locally, even after reopening.
A fresh closure observed during publication fences that plan. Registration
checks the closure in the work transaction, and publication checks again
before native writes. A possible earlier write retains its hold for
reconciliation. The ordinary closed-plan sweep cannot issue an operator
amendment. Its existing recovery and withdrawal rules remain in effect.
