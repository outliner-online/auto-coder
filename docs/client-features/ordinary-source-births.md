# Prospective ordinary source births

Phase one of #3147 adds private producer evidence to the existing Codex owner
accounting document. It grants no independent scope, retry, repair, closure or
merge authority. The ordinary mixed-feedback hold and the existing independent
Strong pair consumer remain unchanged. Publication and physical delivery still
use their existing senders, quota admission and receipt handling.

Only a future ordinary publisher invocation with a typed validation context,
contract identity, exact open PR/head/base repositories and refs, current owner
Issue/incarnation/task/launch and complete retained accounting can enroll. Under
owner serialization and the state lock, the canonical intent transaction must
positively report that this writer created the intent. An already existing
intent, including one created by a competing writer, cannot enroll. Missing
contract, owner, review generation, canonical obligation or native accounting
prevents enrollment without changing the ordinary publication decision.
The birth freezes the context, complete accepted canonical obligations and their
versions, publication payload digest and authenticated App seed before the first
native review POST. No receipt or historical operation is upgraded.

The producer seals an existing birth only after normal native acceptance and
exact root reconciliation. The seal retains the authenticated numeric App and
Bot author, native review version, exact root body versions, complete logical
membership and canonical revision. Current target, owner/launch, open epoch and
canonical scope are rechecked under the same owner/state locks. A changed head,
base, incarnation, launch, reopened generation, missing source or changed
obligation leaves the birth unsealed. Recovery may seal an enrolled birth; it
never creates one for an old intent or reconstructs a missing marker. Births and
seals are immutable after their initial writes.

Canonical confirmation is independent of the optional seal. Owner serialization
remains held while the authenticated publisher reads current PR metadata, but
the repository-wide slot state lock is released for that HTTP read. Local state
pins the enrollment, complete owner/accounting/coverage, run, intent and canonical
scope before the read; exact CAS rechecks them, target/head/base and open epoch
under the state lock before sealing. Unrelated owner progress is preserved.
HTTP timeout/status/parse failures keep committed publication honestly CONFIRMED
and publicly successful while leaving the birth unsealed. Canonical confirmation
failure still propagates. Complete confirmed replay is read-only; an exact already-sealed
witness needs no optional metadata read, and a changed or partial sealed witness
cannot renew authority or rewrite history. Native review/root reconciliation and
attachment body/version checks retain their existing strict behavior.
Canonical-only legacy root reconciliation retains its existing authenticated
behavior and cannot enroll or repair ordinary birth evidence. Focused
App, lock-contention, CAS and recovery tests are in
`tests/test_ordinary_source_seal_io.py`.

Every new `CodexWorkAccounting.register` transaction records possible coverage
of pending and sealed births atomically with its operation. Generic, unknown or
unbounded work conservatively covers the source even without matching logical
IDs. The existing verified-subject fence alone can exclude a positively separate
writable subject. Existing unsettled potentially covering operations are recorded
at enrollment too, so a reservation which wins the owner lock before birth cannot
leave a false fresh source. Coverage retains the operation/task/source/baseline,
physical fingerprint and exact known native membership, and never disappears on
receipt loss, rejection, restart or idempotent registration. This is possible
coverage, not positive provider acceptance. Older operation and native receipt
objects are unchanged. Corrupt birth bindings veto new reservations atomically.

The private marker is necessary evidence for a future consumer, not a send
capability. Phase one does not expose ordinary births to pair adjudication or
allow them to bypass any overlap gate. A later consumer must still authenticate
current source and complete inventory, prove every applicable prior scope
independently disjoint, and distinguish prospective coverage from actual attempts
under the existing native fence. Legacy #6109 data is neither enrolled nor replayed.

`tests/test_ordinary_source_birth.py` drives the real App publisher and native
review reconciliation against local captured transport and real storage. It
checks pending birth before publication, atomic coverage before the real captured
WHAM boundary, unchanged unknown bytes across restart, missing/ambiguous/rotated
ownership, missing accounting and native history, reopened generation, a competing
intent, generic reservations, immutable/corrupt bindings and positively separate
subjects. A spawned process proves real owner-lock contention between intent
creation and enrollment, then consumes the birth before publication proceeds.
No test contacts GitHub or a provider. Run the explicit file using the isolated
interpreter, private HOME/basetemp and offline socket guard supplied for the work.

The native journal is repository-wide, while accounting belongs to an owner.
A row outside the current owner is omitted only after matching one unique active
Issue/task/incarnation, its complete exact native reservation group and immutable
repair target, and authenticated distinct writable subjects through the existing
`CodexWorkFence._subject`. Both owners are read under the shared state lock;
this path does not acquire another owner's serialization lock or reconcile or
rewrite its accounting. A foreign accounting receipt need not be reconstructed:
exclusion proves the exact physical group and current subject binding directly,
without asserting that owner's unrelated work is complete. Missing attribution,
legacy or unbounded target bindings, collisions, incomplete groups, contradictory
receipts and shared writable subjects remain holds. Strict raw native validation
still examines every row before classification. The current owner's existing
completeness and reconstruction checks remain unchanged.

`tests/test_ordinary_source_birth_multi_owner.py` admits two active Issues/PRs in
the same repository and sends the other owner's request through the actual
sender and captured WHAM HTTP boundary. Its two indeterminate native rows and
owner record remain unchanged while the current source enrolls, seals and
survives reconstructed publication reads. Negative cases corrupt each required
binding independently. A lock assertion forbids acquisition of the foreign owner
lock during enrollment or sealing.

The dependent pair step still requires one immutable, fully rendered ordinary
proposal (including the prepared wire fingerprint, exact birth/membership and
complete old operation inventory) staged before the mixed-feedback hold. That
same proposal must supply the independent native pair digest and be claimed,
with just-in-time source/owner/target revalidation, in the existing reservation
transaction. Today `capture_ordinary_request` occurs after the mixed guard and
`review_repair_separation.pair_context` accepts only sealed Strong v2 sources.
A birth or a post-reservation provenance capture cannot replace this missing
pre-adjudication proposal binding. The explicit no-authority regression retains
complete #3146 old evidence and proves no extra wire or replay across restart.
No ordinary pair admission is enabled by the multi-owner correction.
