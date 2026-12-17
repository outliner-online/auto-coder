# Durable linked-Issue closure

Post-merge processing journals each closure notification by repository, pull request, the merge commit from the correlated durable merge receipt, and destination Issue before sending it. A fresh PR read must corroborate that exact merged result before linked-Issue delivery begins; a cached pre-merge or mismatched snapshot cannot create another journal identity. Concurrent finalizers and restarted workers therefore share an at-most-once fence.

A missing or failed comment response remains delivery-unknown and is never treated as permission to resend. Reentry can settle that state only from an exact native comment receipt with the expected body and controller identity. Issue closure is tracked separately. An interrupted or response-lost close remains delivery-unknown until native Issue state proves whether the close was accepted; an observed open Issue can then be safely retried, while an observed closed Issue is settled without another write. This allows unfinished closure to recover without replaying the comment, approval, or merge.

On restart and every 30 seconds while running, the repository's merge scheduler
checks the closure journal independently of waiting merge operations. Only an
unfinished destination with the same confirmed GitHub merge receipt qualifies.
The worker refreshes the terminal PR, checks product policy, and limits recovery
to previously reserved destinations still authorized by the PR and binding.
It can reconcile a lost comment response or finish a close. It cannot send a
comment, admit implementation, approve, merge, or supersede the confirmed result.
A merge without a journal entry does not schedule historical notifications.

For uncertain notifications, each eligible pass makes one fresh, repository-scoped
Issue comment lookup using the strict reader (100 comments per page, up to 50
pages). A receipt must uniquely match the notification body, controller login
and verified account ID when available, and the native repository, Issue and
comment URL. A failed, malformed or truncated page invalidates the entire read.
Missing or conflicting evidence leaves delivery unknown. The existing scheduler
paces further checks without an immediate retry or another POST. Once both
effects settle, the scheduler stops reading that destination.

Overlapping pages can repeat a native comment ID. Identical receipt evidence
counts once. If observations of that ID disagree about the body, controller
or destination, neither version confirms delivery, regardless of page order.
When GitHub includes REST links, the strict reader verifies the repository,
Issue and comment ID before returning the same comment fields as before.
