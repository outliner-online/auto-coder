"""Command Line Interface for Auto-Coder."""

import contextlib
import os
import sys
from os import PathLike
from pathlib import Path
from typing import IO

print(f"DEBUG: sys.executable = {sys.executable}", file=sys.stderr)

import click

try:
    from dotenv import load_dotenv
except ImportError:
    # Fallback if python-dotenv is not installed
    def load_dotenv(
        dotenv_path: str | PathLike[str] | None = None,
        stream: IO[str] | None = None,
        verbose: bool = False,
        override: bool = False,
        interpolate: bool = True,
        encoding: str | None = "utf-8",
    ) -> bool:
        """No-op function when python-dotenv is not installed."""
        return True


from . import __version__ as AUTO_CODER_VERSION
from .cli_commands_config import config_group
from .cli_commands_debug import debug
from .cli_commands_deployment import deployment_group
from .cli_commands_health import health
from .cli_commands_lock import lock_group, unlock
from .cli_commands_main import create_feature_issues, fix_to_pass_tests_command, process_issues, serve
from .cli_commands_management import management_group
from .cli_commands_mcp import mcp_group
from .cli_commands_mcp_pdb import mcp_pdb_group
from .cli_commands_pending_work import pending_work_group
from .cli_commands_pr_repair import pr_repair_group
from .cli_commands_pr_safety import pr_safety_group
from .cli_commands_review import review_group
from .cli_commands_usage import usage_amount
from .cli_commands_utils import auth_status, get_actions_logs, migrate_branches
from .cli_helpers import qwen_help_has_flags  # Re-export for tests
from .cli_ui import print_lock_error
from .lock_manager import LockManager
from .update_manager import check_for_updates_and_restart, record_startup_options

# Load environment variables
# We explicitly set override=False to ensure that environment variables exported in the shell
# take precedence over values in the local .env file. This is critical for CI/CD and
# user overrides (e.g. export GITHUB_TOKEN=...).
load_dotenv(override=False)


class ForceAwareGroup(click.Group):
    """Custom Group to handle global --force flag positioned after subcommand."""

    def invoke(self, ctx):
        if "--force" in ctx.args:
            try:
                # Determine which command would be invoked
                # Note: ctx.protected_args contains the command name when invoke_without_command=True
                check_args = ctx.protected_args + ctx.args
                cmd_name, cmd, _ = self.resolve_command(ctx, check_args)

                if cmd:
                    # Check if the command supports --force
                    supports_force = False
                    for param in cmd.params:
                        if final_name := getattr(param, "name", None):
                            if final_name == "force":
                                supports_force = True
                                break
                        # Also check opts just in case
                        if "--force" in getattr(param, "opts", []):
                            supports_force = True
                            break

                    if not supports_force:
                        # Command doesn't support --force, so it must be intended for the main group
                        # Strip it from args to prevent "No such option" error
                        if "--force" in ctx.args:
                            ctx.args.remove("--force")
                            # Enable force on the main group context
                            ctx.params["force"] = True
            except Exception:
                # If resolution fails, let standard click mechanics handle the error
                pass

        # Reject before the root callback can override an existing checkout lock.
        if ctx.params.get("force") and "--review-without-merge" in ctx.args:
            raise click.UsageError("--review-without-merge cannot be combined with --force")
        if ctx.params.get("force") and any(arg == "--outliner-admitted-head" or arg.startswith("--outliner-admitted-head=") for arg in ctx.args):
            raise click.UsageError("--outliner-admitted-head cannot be combined with --force")
        if any(arg == "--cloud-followup" or arg.startswith("--cloud-followup=") for arg in ctx.args):
            # Explicit retry authority must never break the checkout lock.
            ctx.meta["cloud_followup_lock"] = True
        if any(arg in ctx.help_option_names for arg in ctx.args):
            _, command, remaining = self.resolve_command(ctx, [*ctx.protected_args, *ctx.args])
            if command is not None:
                with click.Context(command, parent=ctx, resilient_parsing=True) as child:
                    options, _, _ = command.make_parser(child).parse_args(remaining)
                    ctx.meta["subcommand_help"] = options.get("help") is True
        return super().invoke(ctx)


@contextlib.contextmanager
def lock_manager_context(force: bool = False, *, expected_path: Path | None = None):
    """Context manager wrapper for LockManager that handles force flag."""
    lock_manager = LockManager()
    if expected_path is not None and lock_manager.lock_file_path != expected_path:
        raise click.ClickException("Repository lock location changed or became unavailable during startup.")
    if not lock_manager.acquire_lock(force=force):
        raise click.ClickException("Failed to acquire lock")
    try:
        yield lock_manager
    finally:
        lock_manager.release_lock()


@click.group(
    cls=ForceAwareGroup,
    invoke_without_command=True,
    help="Auto-Coder: Automated application development using Antigravity CLI and GitHub integration.",
)
@click.version_option(version=AUTO_CODER_VERSION, package_name="auto-coder")
@click.option(
    "--force",
    is_flag=True,
    help="Authorize force-enabled operations. Repository lifetime locks still apply.",
)
@click.pass_context
def main(ctx: click.Context, force: bool) -> None:
    if ctx.meta.get("cloud_followup_lock"):
        force = False
    # Only run initialization if not showing help
    # Check for multiple help-related flags to avoid initialization during help display
    has_help_flag = ctx.meta.get("subcommand_help", False)

    if not has_help_flag:
        # Determine which command is being invoked
        invoked_cmd = ctx.invoked_subcommand if hasattr(ctx, "invoked_subcommand") else None

        if invoked_cmd != "management":
            from .release_maintenance import automation_suspended

            if automation_suspended():
                raise click.ClickException("Release automation is suspended for authorized maintenance.")

        # Skip lock check for read-only commands
        management_commands = ["config", "auth-status", "unlock", "get-actions-logs", "mcp-pdb", "management", "health", "usage-amount", "deployment", "pending-work", "pr-repair", "pr-safety", "review"]
        is_unlock = invoked_cmd == "unlock"

        if not (invoked_cmd in management_commands or has_help_flag or is_unlock):
            lock_manager = LockManager()
            lock_path = lock_manager.lock_file_path
            if lock_path is None and invoked_cmd in {"process-issues", "serve", "create-feature-issues", "fix-to-pass-tests", "migrate-branches"}:
                raise click.ClickException("Cannot verify the Git checkout and repository lock location.")

            # Check for existing lock before attempting to acquire
            locked = lock_manager.is_locked()
            if locked and lock_manager.uses_flock:
                if lock_manager.is_flock_file():
                    click.echo("Error: Lock file exists. Repository lifetime lock is held or unavailable.", err=True)
                    lock_info = lock_manager.get_lock_info_obj()
                    if lock_info:
                        click.echo(f"Recorded owner: PID {lock_info.pid}, host {lock_info.hostname}, started {lock_info.started_at}", err=True)
                else:
                    click.echo("Error: Legacy or unreadable repository lock. Verify ownership offline before migration.", err=True)
                sys.exit(1)

            if locked and not force:
                lock_info = lock_manager.get_lock_info_obj()
                if lock_info:
                    is_running = lock_manager._is_process_running(lock_info.pid)
                    print_lock_error(lock_info, is_running)
                    sys.exit(1)
                else:
                    # Lock file exists but couldn't be read
                    click.echo("Error: Lock file exists but is corrupted.", err=True)
                    if force:
                        click.echo("Removing corrupted lock file...", err=True)
                        lock_manager.release_lock()
                    else:
                        click.echo("Use '--force' to remove the corrupted lock file.", err=True)
                        sys.exit(1)

            # --- STARTUP AUTH CHECK ---
            from .auth_utils import verify_github_access

            try:
                # We only check if we are not just unlocking or checking status?
                # The user asked for "startup check", usually implies before doing anything real.

                # If the user is providing a token via arguments, we skip the global check
                # and let the subcommand handle authentication (or fail later).
                # This avoids blocking users who want to override a stale env var.
                if "--github-token" in sys.argv:
                    pass
                elif not verify_github_access():
                    from .worker_startup_failure import persist_startup_access_failure

                    if invoked_cmd == "process-issues":
                        persist_startup_access_failure(os.environ.get("AUTO_CODER_REPOSITORY"))
                    sys.exit(1)
            except Exception as e:
                # The exception might have been logged already, but let's ensure visibility
                if "401" not in str(e):
                    click.echo(f"Error: GitHub access verification failed: {e}", err=True)
                from .worker_startup_failure import persist_startup_access_failure

                if invoked_cmd == "process-issues":
                    persist_startup_access_failure(os.environ.get("AUTO_CODER_REPOSITORY"))
                sys.exit(1)

            # The terminal access-failure capability ends before any command work.
            os.environ.pop("AUTO_CODER_STARTUP_BINDING", None)

            # Recheck the same location after authentication, before dispatch.
            if lock_path is not None:
                ctx.with_resource(lock_manager_context(force, expected_path=lock_path))

        if invoked_cmd != "management":
            record_startup_options(sys.argv, os.environ)
            check_for_updates_and_restart()


# Set the command name to 'auto-coder' when used as a CLI
main.name = "auto-coder"


# Register main commands
main.add_command(process_issues)
main.add_command(create_feature_issues)
main.add_command(fix_to_pass_tests_command)
main.add_command(serve)

# Register commands and command groups
main.add_command(config_group)
main.add_command(lock_group)  # Keep for backward compatibility
main.add_command(mcp_group)
main.add_command(mcp_pdb_group)
main.add_command(management_group)
main.add_command(pending_work_group)
main.add_command(pr_repair_group)
main.add_command(pr_safety_group)
main.add_command(review_group)

# Register top-level utility commands
main.add_command(get_actions_logs)
main.add_command(auth_status)
main.add_command(migrate_branches)
main.add_command(unlock)
main.add_command(debug)
main.add_command(health)
main.add_command(usage_amount)
main.add_command(deployment_group)


if __name__ == "__main__":
    main()
