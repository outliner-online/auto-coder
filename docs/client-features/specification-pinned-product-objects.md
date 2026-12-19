# Pinned product objects for specification preflight

Specification candidate draft, review and repair prepare the exact recorded
product tree before entering the normal local preflight runner. A present commit
or tree is insufficient in a partial clone. Preparation inventories that tree
without traversing commit parents or allowing implicit promisor reads, then reads
its tree and file object bytes, including symlink blobs. Missing objects are
acquired by immutable object ID from the canonical product repository using the
existing repository-scoped contents-read credential. Credentials remain in the
per-command environment, never arguments or persistent Git configuration.

Only the object cache is hydrated. Product HEAD, branches, index and working
files stay unchanged. The controller initializes a disposable preflight Git
repository with the product object format and an explicit absolute alternates
entry pointing to the prepared object database. It then detaches only that
private repository at the pinned commit. This works when the runtime producer's
`_object_checkout` has an unborn HEAD and no refs: constructing the checkout does
not depend on what a local clone advertises or considers empty. No temporary
source ref, source HEAD or source index is created. The alternates entry uses the native
line-delimited path form so the subsequent ordinary local private clone can copy
and resolve it; an unrepresentable newline in the object path fails closed.
Normal private-launch preparation retains its existing isolation and access
boundary. No mutable revision, other remote or repository
is a fallback. A fully hydrated tree performs no acquisition.

Acquisition has one shared 120-second deadline, including inventory, transfer,
pack import and final byte verification. Small gaps use at most four sparse
acquisition rounds, 512 distinct requested object IDs and 128 IDs per fetch.
These are batching limits, not a maximum supported pinned-tree size. A larger
gap, exhausted sparse discovery, or unsuccessful sparse progress selects at most
one full acquisition of the exact pinned commit into an empty disposable bare
repository. Its native fetch uses depth one with filtering, submodule recursion,
automatic maintenance, commit-graph writes, tags and fetch-head writes disabled.
This bounds history acquisition to the pinned commit and its complete tree,
without placing an arbitrary object-count ceiling on legitimate cold checkouts.
Git pack indexing uses one thread; the entire operation remains deadline-bound.

Only the self-contained fetched object pack is imported into the product cache
with native `index-pack`. Temporary shallow metadata and repository bookkeeping
are discarded; product refs, shallow state, config, HEAD, index and working files
are never copied or updated. Full acquisition uses the same canonical URL and
scoped read credential as sparse acquisition. It is not retried within the
preparation. The final pinned-tree inventory and byte read must succeed; failure
or deadline exhaustion remains a distinguishable
`Product source unavailable at <pinned SHA>` deferral. The affected model call and
subsequent publication do not occur. Retrying retains the existing submission
and candidate, and a hydrated tree needs neither acquisition path.

`tests/test_specification_partial_clone.py` uses native `file://` partial clones
and the real candidate/private-workspace boundary. Only the canonical HTTP
transport is mapped to the disposable native Git server fixture; acquisition,
object validation, checkout and binary patch capture are not stubbed. It covers
the missing-blob exit-128 reproduction, exact-tree materialization, already
hydrated retries, unavailable sources and service publication refusal. The cold
control has exactly 3297 distinct missing pinned blobs, matching the independently
reported supported Outliner manifest count. Draft, review and repair materialize
its exact tree through normal private-workspace preparation with one depth-one
fetch; a second call succeeds with the native canonical source made unavailable.
The later unpinned blob remains absent. Failure and deadline-expiry controls prove
that unavailable or late full acquisition cannot reach the affected model call,
import late objects or leave product shallow/fetch bookkeeping.

`tests/test_specification_ref_less_product.py` uses the actual runtime
`_object_checkout` producer and seeds only native commit/tree objects through
`pack-objects`/`index-pack`, leaving its origin config, unborn HEAD, empty ref set
and absent index unchanged. Nine-blob and 3297-blob cases start with missing file
objects and exercise draft, review and repair through the normal private clone
and binary patch capture. Fully hydrated retries succeed with canonical transport
unavailable. Source metadata stays unchanged. Unavailable-source controls refuse
before the backend, and service retries publish nothing until source recovery
continues the same original attempt. Native old-clone behavior is recorded as an
environment diagnostic; the required pinned-tree and private-workspace assertions
are the same regardless of that behavior.

Observability checklist: this preparation feeds the existing candidate service's
deferred result and diagnostic. It adds no processing origin, provider route,
durable resumption path, trace event/schema or dashboard projection field.
Failures occur before a model execution exists, so they must not emit fabricated
model execution or review success events. No production trace change is needed;
the existing diagnostic distinguishes source unavailability. This change concerns
source preparation only and does not change Docker wait budgets.

## Product source citations

Candidate draft, repair and review use `source_evidence`. No-change review uses
per-requirement `anchors`. Each text citation supplies only a tracked regular
file `path` and one-based inclusive integers `start_line` and `end_line`.
The controller checks the pinned Git blob for an in-bounds range containing
nonblank UTF-8 text. LF separates lines. Candidate evidence alone permits
`excerpt` markers for a verified empty tree or a matching binary or empty blob.

New no-change records retain the repository, commit, path, range and blob ID.
To inspect the source later, read the recorded blob with `git cat-file blob <id>`
in that repository and select the cited lines. Historical evidence strings
remain readable unchanged. Location checks establish attribution only. Review,
adoption, coverage, test and CI decisions retain their existing gates. These
checks feed existing review outcomes without changing trace events or dashboard
fields.
