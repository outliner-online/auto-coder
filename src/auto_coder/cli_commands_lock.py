"""Commands for lock management."""

import click

from .lock_manager import LockManager


@click.command()
@click.option(
    "--force",
    is_flag=True,
    help="Force removal of a legacy lock on platforms without lifetime locking",
)
def unlock(force: bool):
    """Report a lifetime lock or remove a legacy platform lock."""
    lock_manager = LockManager()

    if not lock_manager.is_locked():
        if lock_manager.is_flock_file():
            click.echo("No active repository lock. Nothing to unlock.")
        else:
            click.echo("No lock file found. Nothing to unlock.")
        return

    if lock_manager.uses_flock or lock_manager.is_flock_file():
        raise click.ClickException("Repository lock is held, legacy, or unavailable. Unlock cannot remove it.")

    if not force:
        lock_info = lock_manager.get_lock_info_obj()
        if lock_info:
            click.echo("Lock file exists with the following information:")
            click.echo(f"  PID: {lock_info.pid}")
            click.echo(f"  Hostname: {lock_info.hostname}")
            click.echo(f"  Started at: {lock_info.started_at}")

            if lock_manager._is_process_running(lock_info.pid):
                click.echo("\nThe process is still running.", err=True)
                click.echo("Use --force to remove the lock file anyway.", err=True)
                return
            else:
                click.echo("\nThe process is no longer running (stale lock).")
                click.echo("Removing lock file...", err=True)

    lock_manager.release_lock()
    click.echo("Lock file removed successfully.")


# Keep lock_group for backward compatibility (deprecated)
@click.group(invoke_without_command=False)
def lock_group():
    """Lock management commands.

    .. deprecated::
        The lock_group is deprecated. Use 'auto-coder unlock' directly.
    """
    pass
