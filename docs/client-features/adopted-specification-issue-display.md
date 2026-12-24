# Adopted specification display in the original Issue

When the controller records a specification adoption, it schedules an
independent display update on each explicitly adopted product Issue. This
applies to initial adoption and amendments, including native merges accepted
by the existing adoption rules. Existing adoptions are not backfilled.

The Issue shows one **Adopted specification (display only)** section. It links
to the specification PR and the canonical file at the integrated commit.
The adopted Markdown is displayed as literal Markdown so that its references,
mentions and HTML do not act on the product Issue. The controller checks the
pinned file against the adopted member digest. Implementation and review still
use the adopted artifact at its immutable commit. The display is excluded
from the Issue Objective, submitted text, relationship declarations and
contract fingerprints.

The first publication appends the section to the exact Issue body. Later
adoptions replace only the last confirmed section and preserve text on either
side, including whitespace and line endings. An edited, missing or ambiguous
managed section prevents a pending display update. An already confirmed revision
requires no Issue edit. Reconciliation takes the current durable adoption and
does not publish drafts, rejections or merges outside the existing adoption
rules.

Publication requires fresh metadata confirming the identities of both
repositories and that the specification repository is public. Private,
internal and unknown visibility leave the display pending, even when the
product and specification repositories share an owner. Visibility is
observed at publication time. A later visibility change cannot retract copies
already published while the source was public.

## Publication failures

Search the controller log for `Adopted specification display pending` and
the repository and Issue number. The work database retains pending display
work across restarts. Permission denials and changes observed before the
write leave it pending. After a possibly sent write, the controller confirms
only by reading back the exact intended body. If it cannot confirm, later
display writes for that Issue wait for matching readback, including after
restart. Adoption, readiness and implementation proceed independently.

GitHub's Issue API replaces the whole body and does not provide conditional
PATCH here. The controller uses a fresh check of the complete Issue body and
revision immediately before the send and verifies the complete body afterward.
A human edit between that last GET and GitHub applying the PATCH can still
be overwritten and may be undetectable in readback. Visibility can also
change after its last check. Display writers using the same runtime state
serialize per Issue. If an amendment is recorded after an older write has
been prepared, that write can still land before the newer display is sent.
A possibly outstanding older write blocks newer display writes to prevent a
late overwrite. Independent installations do not share these locks and
receipts. See [GitHub REST API conditional request guidance](https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#use-conditional-requests).
