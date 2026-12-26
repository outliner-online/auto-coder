# Local review test workspaces

For editable local Outliner PR reviews, ordinary review and Strong Audit
prepare the server's Mocha and ts-node runtime in the reviewer's private
checkout before a fresh provider turn. When the checkout contains the
standalone `scripts/tests` package, preparation also installs its development
dependencies so `bash scripts/run-env-tests.sh --isolated …` can find Vitest and
`node --test scripts/tests/server-debug-source-revision.test.cjs` can find YAML.
An Outliner checkout without the scripts package or its runner still gets
server preparation. Session continuation keeps the same workspace for that
session. Cloud reviews and read-only reconciliation use their existing
execution paths.

The controller checks the install inputs against the admitted commit and
stages only the package manifest and lockfile for each install. It uses the
worker's Node and npm, explicitly includes development dependencies, uses
integrity-pinned public npm packages, and disables lifecycle scripts. npm
gets a fresh home and distinct empty user and global config files. Repository
npm configuration and ambient credentials stay outside the install.

The scripts package uses a standalone registry-only v3 lock. An offline npm
dry run in the empty staging environment checks that npm can resolve the lock
before downloading artifacts. Preparation checks for the Vitest
executable, the YAML entry point, and installed versions for required packages
and the lock's platform-specific packages for the worker's Node runtime. It
also checks the server's Mocha executable and ts-node ESM loader and recreates
the server-only `shared/node_modules` link inside the private checkout. These
are filesystem checks. Running tests, starting an emulator, applying package
patches, and building native modules are outside preparation.

A settled slot can retain each sealed dependency tree. The next review in the
slot starts with a fresh exact-commit Git checkout and reattaches each unchanged
tree by rename after checking its seal, locked inputs and runtime. A lock
change or a modified tree rebuilds the affected package. A failed preparation
discards the slot, including partial output. Each tier can keep one idle slot.
Concurrent reviews and retained reviewer sessions use separate directories
until execution, worktree handoff and session ownership have released them.
Idle slots are discarded on normal process exit.

The execution trace records preparation independently of test execution or
review verdict. Reuse means every required dependency tree was reused. A
preparation failure records the cause and stops the provider turn. The
existing review and merge gates still apply.

An operator-configured [local review runtime provider](local-review-runtime-providers.md)
takes ownership of preparation for its selected review.
