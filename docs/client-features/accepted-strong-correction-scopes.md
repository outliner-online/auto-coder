# Accepted Strong correction scopes

An existing authorized Strong audit can optionally attest a complete new correction
scope through its existing accepted finding. This extends neither reviewer identity
nor permissions and adds no endpoint, retry switch or provider polling. The server
supplies the frozen older inventory to the normal Strong input; only that normal
revision-bound Strong acceptance can register authority. Closure and native
adjudication v2 cannot create it. Omission preserves ordinary review behavior.

The optional `correction_scope` v1 object declares `exhaustive: true`,
`independently_actionable: true`, exactly one qualified existing `requirements`
entry, `independence_evidence`, and an exhaustive `older_operations` list. Each old
entry binds `operation_id`, `snapshot_sha256`, and complete sorted
`native_membership`. The already-authorized Strong reviewer supplies semantic
independence, explicitly against those named frozen records. Different identifiers,
text or digests never establish independence. V1 supports one complete implementation
finding per accepted result and no regression-gap/sub-Requirement partition.
In v1, shared registered Requirements remain overlapping, including paraphrases. Exact
current authoritative Requirement text is required; Objective or unrelated prose
cannot create a duty. Canonical merged/ambiguous owners are held.

Version 2 is an optional **proposal**, never an independence certificate. It
permits shared or multiple qualified Requirements, each with its exact contract
text. Its `separations` copies, `disjoint` assertion, different IDs, wording,
paths, Requirements, or synthetic accepted-bridge aliases grant no send authority.
A malformed, missing, or contradicted optional separation holds dispatch without
rejecting the otherwise legitimate finding or its ordinary publication. An
invalid proposal cannot register a birth; a valid proposal's sealed birth proves
identity and non-attempt only. V1 acceptance and eligibility remain unchanged.

The independent proof entry is the existing native review adjudication workflow:
`ReviewAdjudicationService.refresh` -> `reconcile_pair_thread` -> `reconcile_thread` ->
`AdjudicationLedger.ingest`. An existing separately allowlisted adjudicator posts
an immutable native v3 decision on the published automated root. The actual
numeric author must be authorized for adjudication and must not be in the root
reviewer/proposer role, even if allowlisted for both. No principal or dashboard
write endpoint is added. The strict v3 envelope retains the existing context,
head, contract, physical source, decision UUID and supersession fields, and adds
`repair_separation: {scope_sha256, relation, exhaustive: true}`. The relation is
`DISJOINT`, `OVERLAP` or `UNVERIFIED`. Only a current, uncontradicted, independently
accepted exhaustive `DISJOINT` verdict can admit a blocked proposed correction.
These decisions never forward rationale as repair instructions, resolve findings,
or create an adjudication repair effect. Native first-write, source-edit/deletion,
revocation, conflicting-tip, stale revision and durable context CAS checks apply.
V1/v2 decision serialization and native scoped-followup behavior are preserved.

For blocked comparable proposals, the normal native context projection presents
only an opaque comparison digest, freshly verified already-public native comment
references and an `UNVERIFIED` template. Private task/incarnation/operation/receipt
identifiers, findings and ledger snapshots never enter that public projection.
The full comparison remains internal. It
binds the entire immutable current accepted source and sealed revision, PR/task,
head/base/contract/policy, owner incarnation and launch, canonical owner and owned
native root/member set, every relevant frozen prior operation with its complete
accepted scope and native group/target/fingerprint, prior canonical scopes, the
canonical ledger revision and the exact in-doubt inventory. The digest is a
binding, not a semantic verdict. Canonical `DISTINCT_DEFECT` identity matching is
advisory text matching and cannot substitute for this separate producer. There
is no new model assessment during dispatch; ordinary eligible work needs no
uncertainty-partition assessment. A legacy/incomplete prior scope cannot expose
a comparable pair or be made exhaustive by an adjudicator assertion.

This is a supported separately allowlisted adjudicator path, not automatic
recovery. The adjudicator must already have authorized access to sufficient
complete evidence; public references and a digest alone cannot establish
separation. Missing access or evidence requires `UNVERIFIED` and held dispatch.
No authentication, configuration or access scope is added.

Optional v3 observations use a separate durable `adjudication_pair_proofs` ledger
with first-write/CAS and the existing immutable source, head and author policies.
Malformed, unavailable, unauthorized, stale or consumed proof cannot change the
general v1/v2 verdict, lifecycle, publication or repair effects. Consumption
invalidates send permission at admission, not source health. Proof transactions
finish before private scope reads/public projection; native admission retains
forward owner -> accounting/state -> adjudication-store lock order. No proof
ingestion holds a store transaction while acquiring an owner lock.

Ordinary intake checks `review_repair_separation.require_independent_pair` before
reserving pending work. The same production reader runs inside
`CodexWorkFence`'s existing owner-serialized `validate_request`, and the existing
final-authority callback re-reads it before native reservation/POST. A caller's
`True` callback or proposer-created birth alone cannot waive the durable fence.
A scoped native caller without the existing controller authority reader is held.
Only the exact accepted finding supplies the new bounded payload, including all
Requirements of a multi-Requirement finding. Old source/operation/receipt bytes
and pending work are not rewritten or replayed. Restart and competing evaluators
retain the existing atomic birth claim and native reservation rules.

An exhaustive old attempt-level `run_started_at` repair and a current shard-level
`started_at` repair can qualify under a shared Requirement only after this separate
producer establishes that their complete corrective effects do not overlap. A
true bound partial overlap or paraphrase with a self-claimed `disjoint` verdict
remains published and held. A separately accepted `OVERLAP` verdict also holds it.
Matching scope bytes alone establish neither equivalence nor separation.

The missing capability for legacy wide unknown operations is an earlier
authenticated exhaustive producer scope with an exact atomic operation/native
membership and immutable target binding. It cannot be reconstructed from a
comment, shared Requirement, new head or new review attestation. The supplied
historical #6107 evidence contains no such complete old record, so it cannot
qualify without replay; this feature neither recovers nor replays it. Validation
uses a future bounded fixture, not a claim about that historical delivery.

`strong_correction_scope.register_births` runs inside the existing owner lock,
then review transition/store locks, after normal authenticated acceptance checks.
Before the accepted result becomes visible it writes a producer birth inside the
existing owner accounting document. The immutable snapshot binds exact source
round/finding/payload, acceptance and finding-set revision, head/base, contract,
policy, open epoch, server reviewer provenance, owner incarnation/task/launch and
writable-head identity. It does not assign old NONE records a birth. A crash after
birth but before acceptance leaves an ineligible orphan and conservatively holds
later overlapping registration. There is no automatic orphan replay or repair.

The bridge enters the Strong sealing extension only when accepted source findings
actually carry `correction_scope`. It must not eagerly obtain a ledger snapshot
for a no-op seal: an ordinary first review with no accepted scope retains its
empty controller references without initializing a canonical namespace or creating
an owner. The original ordinary-reference and invented-reference rejection tests
remain controlling, alongside the real accepted Strong sealing positive.

The actual accepted-finding canonical bridge seals that birth only after observing
the complete, authenticated root publication. It checks exact rendered body bytes
and unique source/canonical owner, then freezes all existing ordinary native
comment identities, root hashes and a sealed revision. Edited, missing,
untrusted or changed membership cannot qualify. Source revision, canonical aliases,
Requirement, outcome and exact unresolved root body are checked again at delivery.

Every tracked native correction lane reaches the existing `CodexWorkFence` and
`CodexWorkAccounting.register`. In that same atomic before-wire transaction,
`claim_sources` consumes the selected exact sealed birth. Broad follow-up, repair,
publication and checkpoint lanes conservatively consume any possibly covered
unattempted births; only positively verified separate writable subjects are
excluded. Unknown subjects are wildcards. Missing CloudRun evidence for a task
with a registered birth cannot fall back to untracked native sending. A scope
attestation alone is never proof of non-attempt, and missing native keys are never
such proof. Exact native receipts remain the only delivery evidence.

Ordinary review intake selects one sealed unattempted source, builds only its
bounded instruction from the registered finding and existing Requirement, and
uses its existing verified Codex-cloud owner. Under the common owner lock it
rechecks the accepted snapshot, complete reconciled old inventory, exact named
native groups and prompt fingerprint. Old native groups use the sender's existing
canonical `sha256(task + NUL + logical_identity)` lookup keys, scoped strict journal reader,
exact operation/source/baseline and full recorded repair target. Since native rows
have no head-repository field, the existing authenticated publication attribution
must positively match the frozen launch/head repository/ref as well. Only persisted
`indeterminate`/`delivered` rows are admissible, and accepted accounting requires
all group rows delivered. Miskeyed, deficient or contradictory old evidence is held
without relocation or repair. The scoped reader validates the entire raw native
object, including every extra row, without the legacy loader's filtering or defaults
for required identity/status evidence. Non-object, incomplete or malformed unknown
rows and duplicate JSON fields hold exhaustive admission. It runs before older-inventory reconciliation and
again in frozen native verification. Ordinary intake also checks it before any
legacy reconciliation for tasks with a registered Strong birth, preventing a
successful legacy reconciliation from saving a filtered document first. The legacy
loader/writer and tasks without Strong provenance retain their behavior. Malformed
raw entries are never removed, normalized or treated as absence by this scope gate.
Immediately before reservation/POST the
existing final-authority callback refreshes origin, open PR, exact head/base,
current contract/policy, root bodies, allowance, draining and pending-effect gates.
The source reader also requires an OPEN/RECURRENCE canonical blocker with no
reconciliation needs, so invalidation/correction or a scope reconciliation hold
revokes eligibility even when root IDs and accepted source bytes are unchanged.
Only two exhaustive approved same-PR scopes can bypass the old wildcard overlap
hold. Shared writable heads across PRs remain overlapping; genuine different
branches retain the reviewed subject-separation behavior. Force cannot bypass
birth, replay, authority or uncertainty checks.

An actual attempt permanently consumes its birth, including pre-wire interruption,
unknown response, positive rejection or later bookkeeping failure. This version
provides no automatic retry of that source. Final-authority refusal before native
reservation removes only its exact shared pending identities; it does not edit an
old attempt. Positive native rejection releases only the current exact shared
pending claim under existing proof rules. Generic exceptions and crash-after-wire
remain fenced across restart. Old source snapshots, native identities and pending
claims are never repurposed or marked delivered by new scope admission.

Legacy, incomplete, unattempted orphan/sibling, edited or unverifiable old scope
makes the context unavailable and prevents mixed delivery. Broad unsupported lanes
remain explicit wildcards; v2 adjudication alone cannot waive them. This is a
future provenance path, not legacy migration. Current #6009 remains held: its
uncertain history has no such complete producer records, and the newer comment
repeats the old executable/type-only coverage obligation. No publication-only
action is introduced. #2889 acceptance clocks and confirmed-delivery checkpoints
continue through their existing sender and series rules; a new actual accepted
correction enrolls through that existing path, without backfilling old clocks.

`tests/test_strong_correction_scope.py` exercises normal Strong parser/acceptance,
durable birth, canonical bridge and authenticated root observation, actual ordinary
intake and the native sender with controlled GitHub/WHAM read/write ports. The
first real send becomes unknown. A supported expanded-closure transition schedules
a later Strong round whose explicit independent failing-shard Requirement is
accepted and delivered exactly once, without seeding a decision, distinction,
birth or receipt. Old scope/native/shared evidence stays unchanged. Controls cover
unrelated/duplicate/whitespace/paraphrase obligations, legacy wildcard, incomplete
or forged old references, missing native membership, stale actor/head/contract,
edited roots/publication, a remote-only head change after outer checks, pending
effects, exhausted allowance, missing owner run,
alternate force lanes, exact cross-lane replay and crashes before acceptance,
before wire and after wire, and native accepted/unknown/rejection certainty when
later lifecycle bookkeeping fails. Miskeyed and wrong-repair-target native rows
remain byte-for-byte unchanged while blocking new sends. Extra null/list/string
or incomplete-object rows also hold, including when a controlled legacy
reconciliation would otherwise succeed; the extra raw rows remain byte-for-byte
intact and no reconciliation or new send occurs. Real competing-process
owner-lock tests revoke canonical authority, add a reconciliation hold, or edit
only the physical root during the wait; all produce zero new POSTs and no new
native source claim. Reconstructed clients/evaluations never duplicate.

Run `bash scripts/test.sh --ci-tests-only tests/test_strong_correction_scope.py`.
The common contested-lock and unrelated-subject controls remain in
`tests/test_scoped_final_authority.py` and `tests/test_codex_subject_separation.py`.
These are controlled production-entry integration tests, not live-service e2e tests.

After #2889 merged, integration with main's bound-draft repair authority retains
the same private final callback and passes its existing strict GitHub client into
origin revalidation. The scoped adjudication callback does the same. Missing or
changed authority remains held; this introduces no caller role, send privilege,
force path or legacy adoption. The real Strong producer/ordinary-intake positive
also runs inside a draft-authority context captured from the existing verified
origin, while preserving the old unknown's source, native and pending evidence.

The `bounded_*` cases run actual Strong acceptance, native root observation,
ordinary dispatch and the real WHAM payload builder/HTTP boundary captured on
`codex.invalid`. Before each independent decision, the proposing finding is
published and its dispatch is proved held. The normal production native service
then accepts a separate actor's literal decision; no test seam seeds authority.
Cases cover shared/multiple Requirements, genuinely bound partial overlap and
paraphrase, missing/forged/proposer-owned/mismatched/stale/unavailable/contradicted
pair decisions, edited independent sources during a real owner-lock wait,
malformed proposals preserving publication, late reservations, restart and
competing workers. The separate stale-binding case changes the canonical
revision after a valid pair was accepted. All old operation/source/native
uncertainty remains unchanged. The existing trace stage distinguishes missing
independent proof, native confirmation, unknown/rejected transport and final
pre-wire refusal. No live provider or GitHub mutation is performed by these tests.

Expected retained canonical-ledger unavailability omits optional pair authority;
ordinary accepted verdicts, publication, effects and subsequent threads continue.
The bounded unavailable-canonical regression captures publication and provider
transport, preserves the prior unknown operation and proves no scoped send.
