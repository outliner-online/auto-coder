# Local job SQLite connection lifetime

Every `LocalJobStore` operation closes its own SQLite connection when the
operation finishes, including early returns, transaction failures and failed
connection configuration. The operation context exits the existing SQLite
transaction context before closing, preserving explicit commits, rollbacks,
compare-and-swap fencing and durable independent reopen. WAL mode, busy timeout,
row conversion, schemas and strict read failure-versus-absence behavior remain
unchanged. Explicit consumers of `_connect()` still receive a raw connection
and own its lifetime; connections supplied to SQL helpers remain caller-owned.

`tests/test_local_job_connection_lifetime.py` counts Linux kernel descriptors
for real filesystem DB/WAL/SHM files during repeated ordinary job, effect and
artifact reads and recovery CLI replay followed by ordinary recovered-publication
proof. It retains Python connection references so collection cannot conceal a
missing close, without forcing collection, changing collection settings or
changing descriptor limits. A transaction-only negative control demonstrates
six retained DB and six retained WAL descriptors from six reads. A caller-held
WAL connection can cause SQLite to defer closed DB descriptors while it holds a
read lock; the regression warms this bounded behavior before measuring repeated
operations. It also verifies transaction exit, failure cleanup and raw-connection
ownership. Existing handoff, runner, continuation, workspace and publication
regressions cover durable claims, results, receipt conflicts and independent
reopen. Run the lifetime regression through:

```sh
bash scripts/test.sh --ci-tests-only tests/test_local_job_connection_lifetime.py -q -s
```

This is observability-neutral: connection resource cleanup changes no processing
origin, admission gate, result, provider route, resumption path, structured event
or dashboard projection. Existing publication and recovery traces retain their
current production-to-view contract.
