# Local Issue implementation start comments

When an authorized local Issue implementation reaches BackendManager's actual
editing-client call boundary, Auto-Coder posts a GitHub Issue comment identifying
the selected backend alias, selected model (or `unknown`), and the durable local
job ID. The comment explicitly describes controller dispatch rather than model
success, edits, tests, publication, or completion. Read-only calls, PR work,
legacy Cloud task dispatch, admission, workspace preparation, backend construction, and the
earlier `provider_entered` checkpoint do not produce this comment.
Both durable runner handoffs and the supported synchronous ordinary-Issue path
bind the same actual client boundary. The synchronous path derives its stable
identity from the dispatch guard's implementation attempt and retains delivery
in the shared local-job database without requiring a model reinvocation.

The development OpenSandbox Issue route reaches the same notifier when the
authenticated broker reports an in-progress native Codex turn for the admitted
execution. The comment uses the model reported by the Codex thread and can be
posted while the turn is running. An ID-only start reply or a refusal before
verified start produces no comment. With an ID-only reply the broker still
verifies completion of the identified turn. Delivery is independent of the
eventual turn or handoff result.

The native `codex-exec-cloud` client uses the same delivery marker and identifies
the dispatch as Codex Cloud, including when the configured alias has another name.
It queues the notice when the client call unwinds. This gives the stdout observer
time to reject an incomplete stream or a conflicting start before the one notice
is sent. A verified native receipt for the exact execution, workspace invocation,
and durable job owner supplies its Codex app thread URL
(`codex://threads/<uuid>?hostId=durable`),
including when the final answer is `CANNOT_FIX` or the CLI exits unsuccessfully.
Missing or ambiguous proof produces a Cloud dispatch notice without a URL.
The saved notice carries the same URL and marker through delivery recovery.
A crash before the notice is queued can leave no notice. Recovery never derives
a URL from an in-progress receipt or submits another invocation for a notice.

The local job database retains the observed start and its delivery state
independently of job completion. A deterministic hidden marker derived from the
attempt-bound job ID supplies exact remote evidence. Transactional claiming
allows only one publisher to move a pending or definitely-unsent notification
into an indeterminate in-flight state. A successful POST records confirmation;
an ambiguous POST remains indeterminate and is only confirmed by a fresh strict
Issue-comment read containing that exact marker. Missing or unavailable evidence
never authorizes another POST. A failure known to precede transmission remains
definitely unsent and may be retried after restart, including after job
settlement, without invoking the model again.
Typed GitHub admission deferrals whose request outcome is definitely not sent
remain in that retryable state; recovery may POST them once the governor permits
traffic. Claim, recovery-enumeration, and receipt-write failures emit explicit
diagnostics while leaving their prior durable delivery knowledge unchanged.

Notification storage, POST, and reconciliation failures are diagnostic side
effects only. They cannot stop or reclassify the local invocation, consume a new
implementation slot, reopen a job, or alter publication and settlement. The
comment deliberately avoids the attempt manager's `Auto-Coder Attempt:` and
numeric `Attempt #N` forms, so it does not increment Issue attempts or authorize
another dispatch.

Regression coverage is in `tests/test_local_issue_start_notification.py` and
exercises the actual local-client observation boundary, negative read-only and
pre-boundary cases, exact-marker ambiguity reconciliation, unavailable reads,
post-settlement recovery, attempt-parser isolation, and a barrier-synchronized
transactional publisher contest.
The ordinary controller and durable runner replay in
`tests/test_cloud_issue_start_notification.py` uses a synthetic Cloud transport
and local Git fixture for an admitted managed push on Issue number 6240.
The OpenSandbox replay in `tests/test_opensandbox_issue.py` drives ordinary Issue
admission, the durable runner and the broker using fake external transports.

Indeterminate comment readbacks reserve a per-notification 60-second eligibility
window in the authoritative local-job SQLite row before strict GitHub I/O. A
successful non-match or read failure extends that deadline to at least 60 seconds
after completion; typed GitHub deferrals also retain their later retry deadline.
Ordinary repeated polls and store/controller reopen cannot shorten it. A crashed
read reservation becomes eligible again at its retained deadline. Old databases
receive a zero-default deadline, allowing their first recovery without a reset.
The deadline-column migration first probes the schema without acquiring a writer
lock, so opening an already-migrated WAL database remains possible while another
caller holds a writer transaction. Only a missing column acquires a short SQLite
writer transaction, rechecks the schema, and adds the column if still absent.
Concurrent constructors opening an older database serialize this migration and
preserve the retained notifications. Unrelated database errors still propagate.
Eligibility is claimed atomically, so competing controllers cannot consume the
same due slot. The shared GitHub governor still gates every eligible read.

Missing or unavailable comments preserve indeterminate delivery and the original
diagnostic/receipt; only the existing exact marker confirms it. Pending and
definitely-unsent notifications retain their normal send paths, independent of
other notification identities, repository, Issue open/closed state or job
settlement. This does not alter runner polling, implementation admission,
capacity, provider execution, or external publication providers.
`tests/test_local_issue_start_notification_pacing.py` drives ordinary runner polls
through the real Issue adapter, notifier, strict GitHub client and fake physical
HTTP transport with controlled time and temporary SQLite stores. It covers
non-match, restart, read failure, governor deferral, eventual confirmation,
legacy-row migration (including two concurrent missing-column probes), mature
store opens under writer contention, independent send paths and concurrent
read-slot claims.
