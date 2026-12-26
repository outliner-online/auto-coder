# Lock Mechanism

## Repository startup

Before authentication, `process-issues`, `serve`, `create-feature-issues`,
`fix-to-pass-tests` and `migrate-branches` require a Git working tree with
a resolvable lock location. Git must identify the working tree containing the
current directory and its Git directories. When set, `AUTO_CODER_WORKSPACE_ROOT`
must be absolute and match that working tree's root. Git directory, worktree,
common directory and index overrides make the checkout ambiguous.

Startup refuses a failed lookup or a changed lock location at acquisition,
including with `--force`. Neither `--repo` nor a temporary directory name
substitutes for a checkout. Help and repository-independent utilities such
as `auth-status` remain available outside a checkout.

## Legacy lock protocol

The legacy file protocol below applies on platforms without the Linux lifetime lock.

  lock_mechanism:
    description: "Prevents concurrent auto-coder executions to avoid conflicts and data corruption"
    behavior:
      - "Automatically acquires a lock before executing any command (except read-only commands like 'config' and 'unlock')"
      - "Lock files are stored in the repository's .git directory as 'auto-coder.lock'"
      - "Lock information includes PID, hostname, and start time"
      - "Automatically detects stale locks (process no longer running)"
      - "Lock is released when command completes successfully"
      - "Supports context manager protocol for safe lock acquisition and release"
    usage_patterns:
      context_manager:
        description: "Recommended pattern using Python's with statement"
        example: |
          with LockManager() as lock:
              # Lock is automatically acquired here
              do_work()
          # Lock is automatically released here, even if an exception occurs
        benefits:
          - "Automatic cleanup even on exceptions"
          - "More Pythonic and readable code"
          - "Prevents accidental lock leaks"
      manual_management:
        description: "Explicit acquire/release pattern"
        example: |
          lock = LockManager()
          if lock.acquire():
              try:
                  do_work()
              finally:
                  lock.release()
        use_cases:
          - "Complex control flow requiring early release"
          - "Legacy code compatibility"
    commands:
      auto_lock:
        description: "Lock is automatically acquired by default for all commands"
        exceptions: "Read-only commands ('config', 'unlock', 'auth-status', 'get-actions-logs', 'mcp-pdb', 'health', 'usage-amount')"
      unlock:
        description: "Manually remove a lock file"
        usage: "auto-coder lock unlock"
        options:
          - "--force: Force remove lock file even if process appears to be running (use with caution)"
        behavior:
          - "Shows lock information before removing"
          - "Prevents removal if process is still running (unless --force is used)"
          - "Automatically detects and removes stale locks without --force flag"
    error_handling:
      concurrent_execution:
        description: "When another instance is already running"
        message: "Displays error with lock information (PID, hostname, start time, status)"
        action: "User must wait for existing instance to complete or use 'unlock' command"
      stale_lock:
        description: "When lock file exists but process is no longer running"
        detection: "Checks if PID is still active using os.kill(pid, 0) on Unix or OpenProcess on Windows"
        action: "Safe to remove without --force flag"
    technical_details:
      implementation: "LockManager class in src/auto_coder/lock_manager.py"
      cli_commands: "src/auto_coder/cli_commands_lock.py"
      integration: "Lock check in cli.py before command execution"
      storage_format: "JSON file with pid, hostname, and started_at fields"

## Linux repository lifetime lock

On Linux, CLI commands that acquire the repository lock share a nonblocking
exclusive kernel flock on `auto-coder.lock` in the common Git directory.
Ordinary `process-issues` starts use this lock whether invoked directly or
through a deployment launcher. Linked worktrees use the same lock inode. The
CLI checks for an existing holder before authentication and acquires the lock
before running the command. The owning process holds the descriptor until
command exit, including shutdown and drain. Process exit or exec closes the
descriptor. Subprocesses do not inherit it across exec.

The file remains at the same path across releases and process exits. Its
protocol header identifies a lifetime lock, and the PID, hostname and start
time after the header are diagnostics. A previous diagnostic record does not
block startup after the kernel has released the lock. Neither `--force` nor
`auto-coder unlock --force` can override a held lifetime lock. `unlock` reports
whether a lifetime lock is held and leaves its file in place.

The Linux path requires a supported local filesystem with flock semantics.
Confirm the type of the common Git directory before enabling the new build on a
deployment. Unsupported filesystems fail closed on acquisition. The checkout
uses one configured worker UID to create and update its owner-only lock. Other platforms retain
their legacy lock protocol and must not share a checkout with this Linux
deployment. Linux resolves real Git checkouts in temporary directories as well.

### Cutover

1. Pause every launcher for the checkout and its linked worktrees. Verify that
   all legacy owners and any in-progress stop or recovery have exited. Keep the
   existing deployment and daemon flocks for their separate orchestration roles.
2. In that offline window, if a legacy PID-only file remains, verify its exact
   origin and owner independently, then clear it using the existing verified
   legacy maintenance procedure. Include per-worktree legacy files. The new CLI
   refuses legacy and unrecognized files, including with force.
3. Switch every entry point that can start a worker or mutate the checkout lock
   to the lifetime-locking build before allowing starts. An older ordinary CLI
   will refuse the persistent file, but older unlock and force paths can unlink
   it. Keep older writers out of the checkout. Any rollback also requires an
   offline window and verified exclusion before changing the lock format.

The Outliner bootstrap retains its existing outer locks and invokes the
upgraded ordinary CLI. The common lock adds no new queue admission, retry, or
provider effect.
