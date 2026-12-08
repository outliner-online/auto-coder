# Reviewing a change specification in its dedicated repository

For work with a recorded implementation/specification repository pair, the
candidate service can open or resume a specification PR in the designated
specification branch. A specification contains the fixed Issue Objective, numbered
Requirements, linked acceptance scenarios, scope exclusions and implementation
guidance. Each member owns `changes/<implementation Issue number>.md`. Members of
a grouped candidate must belong to the same recorded pair and tracking family.

The transitional entry point `SpecificationCandidateService.author` accepts the
sorted implementation Issue numbers and a stable publication attempt. Construct
the service with its two repository-authorized GitHub clients and two local Git
clones whose origins match the recorded pair. The service pins the product
target revision before drafting and verifies the model's cited evidence in
that tree. Retry the same attempt after a missing response. Missing original
intent, conflicting sources and material alternatives surface as decisions.
An authenticated intake can submit an exact choice through `choose_draft` or
`choose`; an Objective change uses the product Issue's existing Objective
preflight and confirmation commands. A reply belongs to the presented request
or candidate occurrence.

`assess` consumes a current specification observation from the controller's
registered planning-PR handoff. It checks the declared changes and each member's
artifact at that commit, then publishes the findings as a commit-pinned review
on the specification PR. A determined repair updates the same PR and requires
review of the new head. Check and review failures concern the specification
repository. Product application CI runs during product delivery.

The controller submits the merge to the recorded specification repository.
Immediately before the request it rechecks the passing review, fixed intent,
open members, approved files, planning checks and native PR head. Issue-closing
links and deferred GitHub merge routes block the request. The merge names the
reviewed head and holds every member against withdrawal while delivery is
uncertain.

If the controller stops between reserving a native attempt and acquiring the
group's permission to send, recovery records that the original attempt can no
longer acquire permission. A fresh attempt can then make the request. An
existing attempt without the registered specification role remains pending.

After a lost response or a restart, the controller reads the original PR and
matches its native merge commit to the approved files for all members. An
incomplete or contradictory result keeps the group pending. A confirmed
integration adopts the specification and leaves the product Issues open for
implementation.
