# Registered specification merge attribution

The registered specification scheduler sends a synchronous, exact-head merge
through the Controller App installation for the recorded specification
repository. The token must have repository Contents write and a verified bot
account. A missing installation, grant or account identity defers before the
merge request. The scheduler retains its registered role, whole-member review,
CI, branch and native merge checks.

GitHub's repository endpoint can return identity to a Metadata read token while
omitting merge settings. The scheduler reads current settings with the
repository-bound Contents write scope already required for a synchronous merge.
See [Get a repository](https://docs.github.com/en/rest/repos/repos#get-a-repository).

The scheduler verifies the recorded repository identity and selects only a
method explicitly enabled by GitHub. It reports distinct deferral reasons for
three explicitly disabled methods and incomplete policy with no enabled method.
Switching away from a rejected method on the same head requires an explicit
false for that method and an explicitly enabled alternative. A missing Contents
write grant leaves automatic merge pending.

The durable attempt records the destination PR, reviewed head, App,
installation and bot account. A successful HTTP response remains pending until
a fresh native PR read identifies the same head, merge commit and App bot
account. A timeout without a correlated response remains unresolved even if
the same head later appears merged by the expected App. The same actor may
have merged it independently. Any later confirmation must establish
correlation to the bound attempt. An unresolved attempt blocks another send.
The same durable claim excludes other specification and cleanup PR sends to
the exact destination branch until the owning work establishes a settled
outcome. A claim includes a fresh native read of the reviewed head and base
before the synchronous request. See [ordinary specification progression](registered-planning-pr-observation.md#ordinary-specification-progression).

The scheduler can independently adopt a native human merge with or without a
previous Controller attempt. It verifies the registered role, exact passing
review and source evidence, successful applicable CI, unresolved review
findings, integrated member files and the native actor's write authority in
the destination repository. It records the native integrated commit as an
externally verified manual adoption and releases the members for ordinary
implementation. An unresolved Controller attempt retains its original outcome.
Missing or conflicting evidence leaves the adoption pending with the reason.

The regression fixture replays the credential-class failure described in
Auto-Coder #3403 using separate local Git histories, temporary SQLite stores and
controlled GitHub API responses. The saved evidence for Outliner-spec #52 is a
user-authenticated automatic PUT on 2026-12-21 at 18:34:35.614 UTC, followed by
HTTP 200 at 18:34:38.002 UTC with request ID
`F6FA:32B722:6DE46D:B2C482:6B29713B`. GitHub recorded integration at
18:34:37 UTC as `cdd32bffdc48fd99f222d9fda0786c09f1b2d73b`. The regression
uses fixture PR numbers, commit objects, actors, installations and tokens.
It establishes neither production installation grants nor a new live App merge.
A live verification requires a fresh registered specification PR in an
authorized destination, verified App installation and Contents write there,
an exact-head outgoing request, and native App actor and merge-commit readback.
