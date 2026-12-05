# Durable per-Issue Objective anchors

Admitted individual and complete direct-child-set specification reviews consume
a repository-and-Issue-number-scoped Objective anchor (Issue #1953). Positively
identified legacy work can migrate its durable first-valid review baseline once
it passes the structural check for its role: a contract-free tracking parent
needs its required Objective, while an implementation child needs its own valid
explicit Requirements. Complete-set capture waits for every member's role-aware
check. Neither a first observation nor creation of review history for a new
unconfirmed Issue can establish legacy eligibility.
New readiness submissions with an identified GitHub revision are captured from
the readiness-label webhook at intake, before the asynchronous invalidation
handoff or validation work is scheduled. Only a delivery verified with the configured GitHub webhook secret can establish
Objective provenance. Unauthenticated webhook configurations still enqueue
ordinary invalidations and persist pending intake, but actor fields alone cannot
confirm text. The signed delivery must identify the
allowlisted Issue author as both the Issue owner and the actor applying readiness;
a collaborator's label change remains pending rather than confirming the current
body. Readiness intake first persists that pending state independently of owner
confirmation, so polling can distinguish a new unconfirmed submission from work
with no intake record. A later dispatch snapshot is never promoted to submission evidence. Once readiness intake has identified a new
submission, missing member evidence (including a child without its own confirmed
revision) defers for owner confirmation. Only work with durable pre-intake
legacy evidence retains first-valid-baseline behavior; missing intake evidence
alone cannot establish legacy eligibility. The durable record includes the
repository-scoped store, Issue number, exact Objective text, and attributable
submission/revision identity, so a later body edit or process restart cannot
be mistaken for the submitted purpose. Replaying the same submission is
idempotent. Conflicting attributable submissions stop before drafting and ask
for the exact owner decision; a confirmed replacement also records its fresh
preflight, user-decision identity, and complete predecessor anchor.
Applying readiness to changed wording does not perform a scope preflight and
cannot authorize replacement. The existing signed `/hooks/github` Issue-comment
entrypoint supports an explicit owner request and a separate subsequent decision.
Both must be created, unedited comments by the allowlisted Issue author, with the
same authenticated sender. This uses the existing webhook secret; anonymous
`/api` diagnostics, Dashboard PR-adjudicator credentials and management-operation
authorization do not acquire Issue-owner approval authority.

To request assessment of a pending scope, create this Issue comment, replacing
the placeholders with a new request id, SHA256 of the exact selected Issue body
(UTF-8), and its literal Objective text (without the heading):

```text
/auto-coder objective-preflight REQUEST_ID BODY_SHA256
Exact selected Objective text
```

The body hash identifies the selected revision even though creating a comment can
change GitHub's `updated_at`. The selected text must also match that revision's
single nonempty Objective. The application compares the durable predecessor and
conflicting sources with this explicit selection, records whether it confirms a
missing original, retains the original or replaces scope, and allocates a distinct
scope identity. The preflight preserves the previous exact wording and is valid
for 30 minutes from the request comment's creation. It never adopts text. Pending
scope requests defer review and implementation before new history or model work.
The webhook response includes the persisted assessment and expiry; the Issue's
Dashboard detail records the pending decision. No comments are posted by the LLM
or the controller as part of this local decision operation.

After that preflight, take its server-issued `preflight_identity` from the
webhook receipt or the pending decision in the Dashboard detail, and create a
separate later owner comment:

```text
/auto-coder objective-confirm REQUEST_ID BODY_SHA256 PREFLIGHT_ID
Exact selected Objective text
```

Confirmation must match the assessed repository/Issue, owner, body revision and
literal text and returned preflight identity while the predecessor is still
current and the preflight is fresh. The returned identity binds a reply to an
assessment that actually occurred; knowing the request id before a delayed
preflight is delivered cannot authorize an earlier reply.
A stale reply, expired or mismatched preflight, request-id reuse for another
selection, or ordinary edit never grants replacement authority. An atomic durable
write links the decision comment and preflight to the new anchor and preserves
the complete predecessor. Initial confirmation needs no Requirements in the body.
Conflicting sources can be resolved by explicitly confirming the original text or
a separately assessed replacement; no first-observed body supplies authority.

Restart and redelivery retain these records. The owner can repeat the exact
preflight request with the same request id, revision and text through a new
created comment to retrieve its persisted receipt and re-display it in the
Dashboard after restart. This never renews expiry or assesses a changed
predecessor; a superseded, changed or expired scope needs a new request id. Replaying the accepted current
decision is read-only and does not refresh expiry or rewrite history. Once a later
purpose is confirmed, a consumed old decision cannot restore it. An exact
redelivery of a superseded readiness submission is recognized from predecessor
provenance rather than creating a new conflict; a different submission identity
still requires assessment. A parent whose member evidence is missing, pending,
conflicting, unreadable, or unpersistable defers before scheduling validation or
implementation. The independent Review lane and retained-decision observation
apply the same check before creating review history or reusing a terminal decision.

Anchored text and explicit legacy absence survive edits, relationship changes,
concurrent review work, and restart. Individual and decomposition prompts receive
the immutable original state separately from the current structural extraction,
and Objective evidence never enters the normative Requirement manifest. Invalid,
unreadable, or unpersistable required evidence fails closed before semantic review.
Before semantic execution or cached-result reuse, an anchored current Objective is
compared literally after CRLF normalization and outer-whitespace trimming. Missing,
empty, duplicate, or changed text produces a structured `objective_conflict` and
in-place restoration guidance; legacy `UNANCHORED` Issues continue ordinary review.
With an intact anchor, semantic review uses its purpose only to detect concrete
outcome conflicts and reject adjacent scope, never to promote Objective prose into
Requirements.
Complete-set review preserves a distinct fixed purpose for the parent and every
direct child. It checks both each child's scope and whether their explicitly
contracted outcomes compose to the parent's purpose; tracking parents coordinate
missing ownership rather than receiving a final implementation pass. Set findings
support `objective_conflict` in addition to the Objective-coverage categories that
replaced the former explicit parent-Requirement oracles, and unchanged-purpose
restoration is an in-place repair.
