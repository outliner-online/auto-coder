# Startup recovery for local PR repairs

Daemon startup opens the same repository-scoped local-job authority used by
PR admission and registers CI-failure, merge-conflict, and review-correction
adapters on one bounded PR runner. Before ordinary Issue or PR workers start,
the runner performs recovery-only checkpoint reconciliation and the exact-head
publisher observes retained CI/conflict results. Provider polling starts only
after the startup reconciliation barrier.

Startup only rediscovers publication obligations; it does not invoke the
finalizer directly. Retained retry deadlines and operational blocks therefore
remain authoritative across restart, and publication begins only when the
pending-work scheduler declares the exact obligation eligible. If persisting a
handler outcome temporarily fails after a dispatch, the running scheduler
rechecks interrupted claims on later controller turns and resumes that same
identity after storage recovers, without requiring another daemon restart.
The startup barrier uses strict local-job enumeration: an unreadable database
or undecodable row is retained as startup reconciliation work rather than
being interpreted as an empty repository. The same pending-work controller
retries that repository scan, and fresh provider polling and ordinary workers
remain closed until a successful enumeration completes.

Before reconciling implementation slots, startup checks for interrupted CI
repair releases. A storage failure while listing, verifying or acknowledging a
release keeps the startup obligation pending. On retry, only the recorded
execution under its original owner incarnation can be released. If the slot
write already succeeded, retry can acknowledge it without touching another
execution. A workspace cleanup failure later in startup is logged separately
and leaves independent reconciliation free to continue.

Unfinished CI/conflict publication is represented by a stable pending-work
identity containing the local job and execution incarnation. Repeated runner
notifications and restart scans only ensure that identity exists: they do not
reset its due time, throttle attempts, operational block, or running claim.
The registered handler calls only the PR repair finalizer, so publication
recovery cannot invoke an editor or substitute a newer PR-head identity.

Entered invocations with uncertain ownership remain governed by
`LocalJobRunner.recover_unsettled`; dead or missing process evidence does not
authorize another model call. Foreign-repository rows are excluded by both
runner discovery and finalization rediscovery. The pending-work scheduler's
existing status snapshot exposes unfinished finalization, while finalizer
effect receipts remain authoritative for commit, push, invalidation wake, and
settlement.

Focused coverage for idempotent rediscovery and preserved backpressure lives
in `tests/test_github_pending_work.py`; runner checkpoint and exact publisher
coverage remains in `tests/test_local_job_runner.py` and
`tests/test_pr_repair_finalizer.py`.

## Waiting for commit proof

For an ambiguous commit with no verified candidate, the ordinary finalization
handler retains the same job and execution under `indeterminate_local_commit`.
The scheduler sets the next fallback at least one hour after the decision
and preserves later admission deadlines. A scan, rediscovery or restart cannot advance this deadline.
An accepted signed pull request webhook with a delivery ID can advance
the same wait when the journal has a completed commit receipt matching
the original artifact, execution, current workspace HEAD, parents and tree.
The webhook supplies no publication authority. Concurrent admission delays
and running claims remain intact. There is no separate evidence watcher. An operator can request an earlier check with
the exact pending-work retry after new evidence becomes available.

The finalizer checks the artifact and local recovery evidence before reading
PR metadata. A consumed intent at the original HEAD needs no PR read. A
preparation that passes local checks still needs fresh target and guard
observations, exact attribution and the one-time dispatch transaction.
Local mismatches stop before any remote lookup. Checking a retained
binding can require one controller account lookup per fallback. An
attribution mismatch stops before target metadata or strict history,
which can itself read metadata twice and page through commits. A validated candidate follows the existing publication checks.
No timer or retry grants commit or push permission.

For a live check after rollout, compare equal windows of normal development
logs for an unchanged retained repair. Count strict PR metadata responses
separately from ordinary repair holds. Compare the bounded reason, next
deadline and unfinished effects across early wakes and a due interval.
Exclude other readers where attribution is available and report uncertain
attribution separately. Do not replay historical work or collect payloads,
credentials or workspace contents.
