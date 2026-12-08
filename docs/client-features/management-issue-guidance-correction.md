# Retired management Issue guidance correction

The management MCP no longer accepts correction, publication, or status requests for a product Issue's implementation guidance. Both Beta and Release remove the private writer and the Supervisor forwarding routes. The old environment option and repository backend selector are ignored on upgrade.

Record the requested outcome on the product Issue. The specification PR in the paired repository contains the reviewable implementation contract. Changes to an adopted contract go through a specification amendment PR. The terminal Issue comment links the product and specification history. Management status, PR diagnostics, reevaluation, and ordinary operation receipts keep their existing interfaces.

## Retained operation history

Workers leave existing `issue-guidance-corrections.sqlite3` files untouched, including queued generations, proposed text, saved receipts, and publications with an unknown result. Startup and restart do not generate text, resubmit a PATCH, acknowledge a previous PATCH, or change those records. Operators investigating older activity can inspect a read-only copy of the stored journal and the native Issue edit history. A pending or unknown operation alone supplies no evidence that GitHub accepted an edit.

Release installations with a prior maintenance suspension retain their original supervisor journal and suspension. The local operator may inspect the retained state or stop an existing maintenance process. [Retained Release maintenance](release-maintenance-startup.md)
