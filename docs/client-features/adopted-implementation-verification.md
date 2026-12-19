# Implementing and verifying an adopted change

The implementation worker receives the full adopted change from the planning
repository at its integrated Git commit. Its prompt identifies the product
Issue, the product target branch, the canonical specification file and the
specification PR. The normative requirements travel with the implementation,
its corrections and its reviewers. Discussion and acceptance examples provide
context. A conflict with a lasting product guarantee needs an explicit
specification decision.

A registered product PR identifies both the immutable specification file and
the planning PR in its description. A verifier checks the actual product diff,
repository, branch and head, then associates each requirement with its observed
behavior and evidence. Product changes can include lasting regression tests
and permanent documentation. The planning repository owns the transient change
specification and its eventual cleanup.

Verification is specific to the product revision and the specification
adoption. A replacement adoption or a new product head requires new
verification, including when the new specification has identical wording.
Resuming a local job also checks its original publication scope and adoption.
A pending amendment continues to allow work against the active baseline as
described in [Adopted specifications and concurrent changes](adopted-specification-ordering.md).

An empty implementation diff starts verification of the product target commit.
Every requirement and the applicable checks must pass at that commit. The
durable result includes its verification ID. A changed target, missing object,
unavailable check or unresolved requirement leaves work pending. The product
ordering authority separately decides terminal delivery.
