# Exact manual Issue publication recovery

Completed durable Issue jobs defer with `remote_head_conflict` when their retained
work branch already has a different remote SHA. Neither matching files nor an
existing-looking PR authorizes ownership. The finalizer preserves commit, push
and provider-create checkpoints and records the diagnostic separately in
`publication_head`. Ordinary publication uses a non-forcing push whose first
rejection cannot enter generic pull, formatter, or model recovery. Existing
exact-head publication and external-PR ownership rejection retain their gates.

An operator may authorize one retained, completed result through the existing
authenticated `pr-safety` CLI group:

```text
auto-coder pr-safety recover-issue-publication --repo owner/product \
  --job JOB --pr NUMBER --expected-head REMOTE_SHA \
  --expected-parent SOURCE_SHA --expected-result RETAINED_SHA \
  --expected-owner OWNER_INCARNATION --expected-execution JOB_INCARNATION \
  --expected-adoption ADOPTION_ID --reason "Explanation of manual recovery"
```

This uses personal operator authentication with a fresh native user identity and
repository push permission. Controller installation credentials do not confer
operator authorization. It uses existing local job and slot stores and repository
deployment ownership policy; there is no HTTP route or credential configuration.
Missing authentication, permissions or retained evidence refuses recovery. The
command does not start a worker or another implementation turn.

The current owner/generation, execution, admitted attempt, adopted specification,
and resolved repository pair must still agree with the completed job. The retained
commit checkpoint must already exist. Both native commits must have exactly the
pinned source as their sole direct parent and identical full Git trees. Each
retained committed blob and Git mode must match the authenticated result manifest,
with no missing publication paths. A fresh, complete native lookup must find
exactly the selected open PR in the canonical product repository with the exact
recorded base/head repositories and refs and explicitly authorized head SHA.
Titles, bodies, branch names and closing text provide no authorization.

The separate `operator_recovery` receipt retains the exact request, authenticated
operator, tree, owner generation, adoption/pair, result artifact, source, refs and
attempt identities. It is recorded atomically before ordinary role association.
It neither backfills `pr_dispatch` nor records a fictitious push. Interruption
before the receipt leaves automatic publication deferred; interruption afterward
can replay only that exact authorization. Pending replay revalidates native Git,
PR, owner and adoption evidence, including a second check immediately before role
confirmation. Unavailable, conflicting or changed evidence stays pending without
replacing the receipt. Settled receipts remain historical publication evidence;
later ordinary PR commits do not rewrite the retained implementation result.

Successful recovery confirms the ordinary implementation role, retains its
adoption authority and associates the PR with the existing Issue owner. Normal PR
polling then uses ordinary managed review, CI, approval and merge gates. Recovery
never creates a PR, rewrites a remote branch, force-pushes or fabricates a provider
creation receipt. Adoption authority remains separate from Git push and slots.

Ordinary PR ingress independently consumes this receipt in
`_record_non_jules_pr_attribution` before the retired-Jules classifier. A role is
only an index into evidence: the reader requires the settled completed local job,
its authenticated result artifact, completed commit/PR/association receipts, a
completed operator receipt, exact local dispatch and owner incarnation/generation,
and the current adopted managed assignment. It reads the canonical open native PR
again, checking both repositories, base/head refs, PR number and current head.
Missing, supplied-only, stale or contradictory evidence supplies no provenance.
The internal origin is `operator-recovery`, never Codex/provider-created or
provider-published. No GitHub body marker or special author identity is required.
The classifier still gives genuine historical Jules associations and selected
candidate rules their existing authority; independent recovery does not erase
them.
The subsequent Codex task-body projection also revalidates the recovery and
reports it as inapplicable to native Codex publication. A closing reference and
older accepted task intent cannot turn this recovered local result into a new
provider attribution or cause a synthetic task link to be written.

Each recovered-origin invocation bounds its repeated managed-family checks to one
private synchronous validation phase. Two native topology scans establish the
initial stable snapshot. Nested checks reuse the verified relationships and
the exact member’s native identity and open state from that snapshot while
rereading local plan, member eligibility, adoption and ownership. Reuse requires
the same client, repository/Issue, submitted plan, authority namespaces, native
read generation and all members' durable delivery revisions. The fixed interval
is 30 seconds after initial verification and includes the closing verification;
it never renews on reuse. Before returning origin, an independent native graph
scan must exactly match the initial snapshot, member eligibility is reread, and
the current local receipts, assignment and exact native PR head/base are checked
again. The original deadline, plan, authority, reader generation and member
delivery revisions must still hold after the final native PR read and local
receipt checks. This last check does not scan the graph again or extend the
window. Changed, expired, incomplete or unavailable evidence supplies no origin.

This phase accepts no supplied snapshot or authorization flag. It does not cross
provenance invocations: attribution, task projection, another ingress and effect
revalidation each retain independent proof. The ordinary five-second read-only
family routing pass remains unchanged. Immutable adopted Git objects use the
existing per-client/adoption verified-artifact scope only within that invocation.
No state, result, operator receipt or provider evidence is rewritten by reuse.
`tests/test_recovered_pr_family_validation.py` measures the public PR processor
through its real CI/review routing gate using a six-node submitted family and a
controlled primary-quota oracle. It counts strict controller Issue adapters and
HTTP GETs independently and reports other native authority namespaces separately.
Each proof uses 48 initial and 25 closing Issue reads. The last read confirms
the target revision after all siblings have been scanned. Across three independent
proofs the fixture uses 219 instead of 231 Issue reads. With 1.1 seconds per
Issue request and other operations held constant at zero elapsed time, the
closing interval costs 27.5 seconds. Repeating four interim reads would take
31.9 seconds including the last eligibility check. At 1.3 seconds per request
the independent closing scan alone exceeds the deadline and still defers.
These are simulated transport timings. A deadline expiry is reported separately
from an invalidated observation. Neither diagnostic includes Issue content.
Run it with `bash scripts/test.sh --ci-tests-only
tests/test_recovered_pr_family_validation.py`.

Later normal correction heads do not change the original receipt or claim its
original result. They can be recognized as `operator-recovery-continuation` only
for that same current managed PR assignment, with fresh native Git comparison
proving the exact recovered commit is the ancestor of the current SHA. Diverged,
replaced, unavailable or changing heads stay Unknown. This proves continuation
of the managed publication, not who authored later commits or that they passed
review. Every current head still needs ordinary review, CI, approval and merge
gates. A comparison that cannot prove the current tip fails closed.

Before authorization and again before association, recovery rejects authoritative
completed local PR/association receipts or numbered `accepted:`/`reconciled:`
provider receipts naming another PR. A conflicting completed push receipt also
blocks recovery. The real indeterminate push remains untouched.

The dashboard uses `issue.local-publication-finalization`: automatic conflicts
remain deferred with `pending_reason=remote_head_conflict`; explicit recovery
reports `manual_recovery=true` and its actual completed/deferred outcome. See
`docs/dashboard-observability.md`. Run `bash scripts/test.sh --ci-tests-only
tests/test_issue_publication_recovery.py tests/test_issue_job_finalizer.py
tests/test_issue_publication_recovery_ingress.py tests/test_git_commit.py` for bounded controlled-native and temporary-Git
regressions. They include restart on both sides of authorization, missing,
duplicate and stale PR evidence, mismatched trees/parents/coordinates/authority,
unavailable receipts, a last-moment head change, generic-repair suppression and
mounted detail projection. They make no live-provider or production claims.
