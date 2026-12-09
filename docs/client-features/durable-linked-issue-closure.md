# Durable linked-Issue closure

Post-merge processing journals each closure notification by repository, pull request, confirmed merge commit, and destination Issue before sending it. Concurrent finalizers and restarted workers therefore share an at-most-once fence.

A missing or failed comment response remains delivery-unknown and is never treated as permission to resend. Reentry can settle that state only from an exact native comment receipt with the expected body and controller identity. Issue closure is tracked separately, allowing a delivered notification to be followed by a previously unfinished close without replaying the comment, approval, or merge.
