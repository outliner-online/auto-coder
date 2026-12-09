# Durable linked-Issue closure

Post-merge processing journals each closure notification by repository, pull request, confirmed merge commit, and destination Issue before sending it. Concurrent finalizers and restarted workers therefore share an at-most-once fence.

A missing or failed comment response remains delivery-unknown and is never treated as permission to resend. Reentry can settle that state only from an exact native comment receipt with the expected body and controller identity. Issue closure is tracked separately. An interrupted or response-lost close remains delivery-unknown until native Issue state proves whether the close was accepted; an observed open Issue can then be safely retried, while an observed closed Issue is settled without another write. This allows unfinished closure to recover without replaying the comment, approval, or merge.
