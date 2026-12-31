# Cleanup of a terminal work specification

Once the work journal records product delivery, verified no-change delivery, or an accepted cancellation, the controller reconciles the temporary specification in the recorded planning repository. Startup recovery and periodic maintenance include work whose product Issue is already closed.

The controller publishes at most one cleanup PR for the terminal decision. The PR targets the original specification branch and removes only `changes/<issue-number>.md`. Its body links the product Issue, the accepted specification PR and the historical file. A changed file, a new owner, a pending amendment or an uncertain repository identity leaves the cleanup pending or in conflict. A cancellation before any adoption has no file to remove.

The merge uses the exact reviewed deletion head, applicable checks and review findings in the planning repository. The controller verifies the native integration commit, its ancestry and the deletion before recording the result. A lost create or merge response is reconciled against the previous attempt. An independently removed file is recorded as already clean after verifying the deletion of the adopted file through the recorded branch history.

Cleanup establishes a supported synchronous method for the destination using the
shared policy check. See [Registered specification merge attribution](specification-merge-attribution.md).

The cleanup record preserves the terminal decision, adopted commit and path, cleanup PR, reviewed head and integration commit. An unavailable read or failed cleanup leaves product delivery or cancellation intact. A subsequent restoration of the historical file is reported as a discrepancy and retains the original receipt. The accepted specification remains readable at its commit after removal from the target branch.

A later send can claim the same destination after the retained cleanup attempt
matches its native record and that record confirms the merge. Missing or
conflicting attempt evidence keeps the destination pending. The controller
matches destinations by native repository ID when both records have one and
uses the canonical name for older records without IDs. Existing correctly
settled rows require no migration.

[Managed work settlement](managed-work-settlement.md) describes how the work Issue reports delivery, cancellation, cleanup and its final closure.
