# Submitting a standalone Issue or tracking family

An operator can submit a product Issue or a tracking Issue with its native direct
children. The submitted plan records each member's fixed Objective, complete
original title and Markdown body, native Issue ID, and submission revision.
Configure the product's [dedicated specification repository](dedicated-specification-repository-bindings.md)
and establish the native parent and dependency relationships before submission.
Each dependency must be a direct sibling. If an Issue contains a parent or
dependency declaration, its declaration and native relationships must agree.

```sh
auto-coder management submit-work --repo org/product --issue 12 --request-id release-12
```

For a standalone Issue, this opens or resumes one specification PR containing
`changes/12.md` in the recorded specification repository. For a tracking Issue,
the default group includes every direct child. The parent coordinates the work.
To request separate PRs or smaller groups, include every child exactly once.

```sh
auto-coder management submit-work --repo org/product --issue 12 --request-id release-12 \
  --group 17,19 --group 23
```

The command reports the plan ID and the state of each selected group. Retry the
same request after an interrupted publication. The running controller resumes
accepted groups across restarts and reviews each registered PR. Structural
contradictions block a family. Incomplete native evidence defers it. To revise
a submitted family, explicitly submit its new membership and grouping with a
new request ID and `--expected-plan` naming the plan being replaced.

Management records the request ID before resolving the repository pair. If the
request stops before a plan accepts the original snapshot, retrying that ID
cannot take a new snapshot. Resolve the original deferral and submit the current
Issue with a new request ID. Once a plan has accepted a request, the original
request ID continues to resume that plan.

Native owner intake retains the original title and body for every member before
resolving the repository pair. If the pair is temporarily unavailable, a later
worker can resume the same owner event and use those retained bytes after a
title or context edit. Resumption requires current owner authority, an
applicable submission event, open members, the same fixed Objectives, and the
same membership and prerequisites. On pre-plan replay, the controller checks
the complete native timeline for each changed child. Closing or reopening the
root or a changed child after submission requires a fresh owner submission.
Missing or unverifiable original evidence defers admission and may require a
new owner submission.

Each child owns one file and one adopted revision. A shared candidate receives
a review of the individual documents and of the family at the same commit.
Every included document must pass before the controller adopts any member.
Specifications can be written before prerequisites are implemented.

After specification adoption, each maintenance cycle checks the implementation
queue. If a normal slot is already free, the worker can start the adopted
revision in that cycle without another webhook or label change. If slots are
full, eligible work stays queued. Once the worker records ownership of that
generation, later maintenance cycles skip it.

Independent children can use available slots concurrently. An integrated
product PR or verified no-change delivery satisfies a direct prerequisite.
Specification cleanup can continue while a dependent starts. The tracking
Issue completes after every intended child has successful product delivery
and its specification cleanup has settled. A cancelled child keeps that family
pending for owner disposition.
