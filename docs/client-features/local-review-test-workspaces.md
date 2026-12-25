# Local review test workspaces

For editable local Outliner PR review, ordinary and Strong Audit prepare the
server Mocha and ts-node runtime in the reviewer's private checkout before a
fresh provider turn. The checkout starts at the admitted commit. Both routes
still load their existing CI and contract evidence. Session continuation keeps
the same workspace for that session. Cloud reviews and read-only
reconciliation use their existing execution paths.

The controller installs the development dependencies from the server package
manifest and lockfile. This uses Node and npm from the worker, integrity-pinned
public npm packages, and an isolated install directory and home. It disables
lifecycle scripts, uses distinct empty npm user and global config files, and
does a filesystem readiness check for Mocha and the ts-node ESM loader. It
recreates the server-only `shared/node_modules` link inside each private
checkout so shared sources can resolve the server's dependencies. Running a
test, starting an emulator, applying package patches, and building native
modules are outside this preparation step.

A settled slot can retain its dependency directory. The next review in that
slot checks the dependency seal and the identity of the locked inputs and
runtime. It starts from a fresh exact-commit Git checkout in the same directory
and reattaches unchanged dependencies by rename. A changed input, runtime, or
dependency tree requires a new install. Only the dependency tree survives
slot cleanup. A failed install discards its partial state.

The process keeps at most one idle slot per tier. Concurrent reviews and
retained reviewer sessions own separate directories until execution, worktree
handoff and session ownership have released them. Idle slots are discarded on normal
process exit. An unsettled writer keeps its existing ownership, so that slot
is unavailable to later reviews.

The execution trace records the preparation outcome independently of any
test execution or review verdict. A preparation failure stops that provider
turn and records the cause. The existing review and merge gates still apply.
