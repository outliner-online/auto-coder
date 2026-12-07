# Exact legacy maintenance source qualification

Issue #3054 has a dedicated operator qualification path for exactly
`outliner-online/auto-coder` and `refs/heads/release-maintenance`. It creates no
main tested-source tag, moves no beta/release pointer, changes no repository
settings and performs no installation. PR #3052 and its PR-origin checks cannot
qualify the landed commit. The earlier mutable-branch manual Source recipe and
schema-v1 local records are not accepted.

## Source and operator-stage boundaries

The existing `test-source-for-runtime.yml` still selects main pushes, PRs and
manual runs. Its jobs check out `github.sha`; `source_ci_runtime.py` binds that
checkout, event, run head and attempt. Its strict
`verify_current_source_attempt` still rejects non-PR checkout/run-head mismatch.
Main publication (`publish-tested-source.yml` / `tested_source_refs.py`), main
promotion and Beta acceptance retain their original workflow/path/event rules.

The separate `qualify-maintenance-source.yml` workflow has the same source quality,
dynamic planning, complete shard selection and coverage aggregate responsibilities.
It uses Python 3.12, locked dependencies, the repository hygiene/Black/isort/
Flake8/mypy/CLI checks, the Python-only management fixture, real headless Chromium,
and `-m 'not opencode_live' --cov=src/auto_coder --cov-report=`. Optional timing
cache/history reports are omitted; mandatory work, native receipts and coverage
remain required. Regression assertions compare this dedicated orchestration with
the original mandatory profile so it cannot silently drop that work.

`management/version_staging.py` authenticates existing tested-source records for
modern management staging. Accepted-source Release worker deployment additionally
requires its catalog/acceptance and lifecycle fences. Neither is the historical,
operator-owned installation of this fixed legacy branch. No fixed legacy stage/
install adapter was found in this checkout. `release-maintenance-startup.md`
assumes an independently verified staged runtime; activation is not source
qualification or installation. The pre-switch handoff below remains external.

## Trusted launch before candidate execution

The operator dispatches **Qualify Legacy Maintenance Source** on **main**, with
one input, `source_sha`: the exact full lowercase 40-character landed SHA.
Do not dispatch the Source workflow or this workflow on the maintenance branch.
No automation in this patch dispatches either workflow.

The dedicated launch job is admitted only in the fixed repository on
`refs/heads/main`. It checks out `github.sha` with credential persistence disabled
and executes only that trusted source. Before any candidate job is eligible,
`scripts/maintenance_source_ci.py launch` checks:

* native `GITHUB_WORKFLOW_SHA`, `GITHUB_WORKFLOW_REF`, `GITHUB_SHA`, `GITHUB_REF`,
  local checkout HEAD and event identify this dedicated main workflow revision;
* REST `/actions/runs/<run>/attempts/<attempt>` identifies the same repository,
  workflow ID/path, main dispatch, trusted run head and exact attempt;
* REST `/git/ref/heads/release-maintenance` selects the exact input SHA.

A short SHA, tag, alternate branch, PR run, foreign path/repository, changed tip
or mismatched revision/attempt prevents staging and blocks candidate dependencies.
There are no branch rules or settings changes and no branch freeze assumption.
A branch advancing after this check cannot redirect candidate checkout: every
candidate job consumes the validated **full SHA output**, never the mutable ref.
Later proof/stage verification also rejects an advanced maintenance tip.

The launch uploads `maintenance-launch-<run>-<attempt>` before dependent jobs
start. This native immutable artifact contains canonical `binding.json`, exact
plan `context.json`, and the launch-revision receipt producer/runner. The binding
contains repository, maintenance branch/SHA, trusted workflow revision/path/ref,
workflow ID, run and attempt. The context explicitly separates the candidate
checkout SHA from the native main event/run head and hashes the launch binding.
No source/run identity is spoofed or relabeled to make a legacy verifier pass.

Quality, planning and shard jobs depend on completed launch and check out only
its SHA output, with `persist-credentials: false`. The workflow and every job
have only `contents: read` / `actions: read`, with no secrets or publication job.
Candidate code executes only in these disposable test jobs. The launch-staged
`maintenance_shard.py` loads its adjacent receipt producer under the original
plugin name, preserving existing candidate selector/fingerprint behavior without
requiring a candidate workflow or new candidate adapter. Native run/event/job/SHA
checks remain active. The worktree supports normal test outputs; it supplies no
GitHub write credential or permission to publish a source tag.

The aggregate runs the trusted launch revision's verifier and locked interpreter
from a separate directory under the runner temporary root. An exact candidate
checkout is read as source data for coverage reports. The aggregate never installs
or executes that candidate; its trusted Python commands use `-I` and absolute
paths outside the candidate checkout. It requires successful dependency jobs,
then the maintenance identity gate and the shared native job/receipt validator,
followed by complete coverage combination/upload. Sharing the native checks does
not change the original main verifier's identity gate or accepted workflow path.

## Read-only proof and operator handoff

Use a separately reviewed, clean trusted tool installation containing
`auto_coder.maintenance_qualification`, with Python 3.12 and locked dependencies.
Never run it from the candidate checkout/environment. Its public GitHub client
uses unauthenticated GETs and does not discover or forward ambient credentials.
No candidate source or artifact is imported or executed by that verifier.

1. Configure operator-owned policy JSON outside candidate control. Its exact
   fields are `repository` (`outliner-online/auto-coder`), `branch`
   (`release-maintenance`), `workflow_revision` (full reviewed main revision that
   contains this dedicated workflow and trusted tools), and `workflow_id`
   (the dedicated workflow's numeric Actions ID). The policy has no branch list,
   pattern, target selector or worker selector. The operator must review/pin the
   actual main workflow revision; there is no hardcoded guessed live revision.
2. After the separate backport lands, dispatch the dedicated workflow on main
   with its full SHA input. Record its native run ID and exact successful attempt.
   A different main revision fails the pinned policy at qualification. Rerun the
   entire workflow if needed: a failed-only rerun cannot borrow an older launch,
   plan or shard. Candidate workflow files are never used as launch definitions.
3. Download the **original ZIP bytes** for that attempt's `maintenance-launch`,
   `source-test-plan` and every `source-test-shard` artifact through the normal
   operator Actions artifact-download boundary. Name each ZIP
   `<numeric-artifact-ID>.zip` in a private directory. Also supply a trusted copy
   of `qualify-maintenance-source.yml` from the pinned workflow revision.
4. In the trusted tool environment run:

   ```sh
   python -m auto_coder.maintenance_qualification \
     --policy /operator/maintenance-policy.json \
     --source-sha <full-landed-SHA> --run-id <run> --run-attempt <attempt> \
     --archives /operator/native-actions-zips \
     --trusted-workflow /operator/qualify-maintenance-source.yml \
     --record /operator/maintenance-qualification.json
   ```

The verifier requires native run head = the pinned **trusted workflow** revision,
not the maintenance SHA. It obtains the maintenance SHA from the digest-verified
pre-execution binding and checks the current fixed maintenance ref. It verifies
original ZIP hashes against native GitHub artifact `digest`, reads only bounded
root JSON entries without extraction, and checks binding/context equality.
The launch job must have succeeded in that exact attempt; its artifact must have
been created within its native job lifetime and strictly before its native
completion timestamp, for that native workflow run/head. Timestamp precision
that cannot establish this ordering is refused, not treated as a pass.
Every other job must start after launch completion. Replacing or creating a
lookalike launch artifact during candidate execution fails this time ordering,
even with a matching name or JSON. Missing native digests/timestamps fail closed.
REST run metadata is not assumed to expose dispatch inputs or a `workflow_sha`
field: the trusted main run head, immutable preflight artifact and staged binding
establish the two distinct identities.

The shared validator still requires the exact planned native jobs, successful
mandatory fixture/browser/test steps, complete paginated artifact inventory,
current-attempt production timestamps, and matching complete native receipts.
The successful trusted aggregate also requires complete shard coverage. Missing
or failed shards, mixed source/plan/attempt, PR evidence, unrelated paths, old
aliases, an unverified archive or a candidate-branch dispatch produce no record.

The schema-v2 local record binds both source and workflow identities, launch and
plan digests, lock digest, run/attempt and native artifact IDs/digests. Creation is
exclusive, never an overwrite. It is **re-verifiable evidence**, not a signed
attestation or main tested-source record. A JSON file alone is never authority.
Retain the original archives: expired, deleted or unavailable GitHub evidence
prevents validation rather than granting an offline waiver. This implementation
has not performed a hosted workflow run or qualification of any live commit.

## External legacy pre-switch validation

Prepare the exact input commit with the existing operator procedure in an
isolated build context. Independently authenticate installed identity, source,
version, lock, content and native staged READY. Export the verified `ReadyReceipt`
fields as `/operator/prepared-build.json`: `source_sha`, `resolved_commit`,
`lock_sha256`, `distribution_version` and nested
`installed_provenance.source_revision` / `distribution_version`. These must be
independent prepared-build observations, never candidate-authored assertions.
The version must end in `+g<full-input-SHA>` without a dirty suffix.

Immediately before any switch, repeat the same command/policy/input/archives/
record with `--prepared-build /operator/prepared-build.json`. It performs fresh
native proof verification, compares the saved record with the reconstructed
result, then joins the exact input/resolved commit, lock and installed provenance.
Any nonzero exit or missing record means **do not switch** and preserve the prior
selection. Exit zero permits continuing only the existing operator procedure;
it supplies no deployment authority and selects no worker.

External integration remains unresolved: the actual legacy stage must invoke
this additional blocking check at its switch boundary while retaining its native
build/READY, instance/ownership/identity, state-preservation, graceful-switch and
rollback checks. This patch does not claim that the external stage was modified
or exercised. Synthetic prepared/prior-stage fixtures prove only the read-only
validation boundary, not live installation or recovery safety.

Run bounded local checks with `bash scripts/test.sh --ci-tests-only
tests/test_maintenance_qualification.py tests/test_tested_source_refs.py`.
Fixtures exercise the dedicated launch, normal native proof, rejected mismatches
and the staging fence without GitHub, providers, credentials or a live target.
This standalone release-engineering path is observability-neutral: it runs
outside Issue/PR processing, changes no processing admission/provider routing or
durable resumption state, emits no processing events and changes no dashboard
view contract. Its proof is not a dashboard worker-ready/deployment-success event.
