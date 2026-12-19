"""Verified, repository-scoped Controller App identity for corrective Git commits."""

from __future__ import annotations

import os
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .github_app_reviewer import load_reviewer_app_config
from .github_controller_auth import ControllerAuthError, ControllerAuthProvider, select_controller_auth, verified_controller_bot_identity
from .llm_backend_config import resolve_repo_override_path
from .util.gh_cache import GitHubClient


class ControllerGitIdentityError(RuntimeError):
    """A nonsecret reason why a corrective commit cannot select its actor."""


@dataclass(frozen=True)
class ControllerGitIdentity:
    repository: str
    login: str
    account_id: int
    app_id: int

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[^/\s]+/[^/\s]+", self.repository):
            raise ControllerGitIdentityError("controller_git_identity: invalid repository binding")
        if not re.fullmatch(r"[A-Za-z0-9-]+\[bot\]", self.login):
            raise ControllerGitIdentityError("controller_git_identity: verified App bot login is unavailable")
        if type(self.account_id) is not int or self.account_id <= 0 or type(self.app_id) is not int or self.app_id <= 0:
            raise ControllerGitIdentityError("controller_git_identity: verified App or bot account ID is unavailable")

    @property
    def email(self) -> str:
        """GitHub's noreply address uses the bot user ID, not the App ID."""
        return f"{self.account_id}+{self.login}@users.noreply.github.com"

    def env(self) -> dict[str, str]:
        """Bind both Git identity roles to one command without changing config."""
        return GitCommitMetadata(self.login, self.email).env()


@dataclass(frozen=True)
class GitCommitMetadata:
    """Commit attribution only. This carries no repository or App authority."""

    name: str
    email: str

    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            "GIT_AUTHOR_NAME": self.name,
            "GIT_AUTHOR_EMAIL": self.email,
            "GIT_COMMITTER_NAME": self.name,
            "GIT_COMMITTER_EMAIL": self.email,
        }


def load_pr_repair_git_identity(repository: str, *, workspace: Path | None = None) -> GitCommitMetadata | None:
    """Read an atomic name/email pair only from the controller's repository override."""
    root = Path.home() / ".auto-coder"
    override = resolve_repo_override_path(repository, override_root_dir=str(root), filename="config.toml")
    if not override or Path(override) != root / repository / "config.toml":
        raise ControllerGitIdentityError("Invalid repository for PR repair Git identity")
    path = Path(override)
    try:
        if workspace is not None and path.resolve().is_relative_to(workspace.resolve()):
            raise ControllerGitIdentityError("PR repair config must be outside the repair workspace")
        for component in (root, path.parent.parent, path.parent, path):
            mode = component.lstat().st_mode
            if not (stat.S_ISREG(mode) if component == path else stat.S_ISDIR(mode)):
                raise ControllerGitIdentityError("PR repair config requires a regular file without symlinks")
    except FileNotFoundError:
        return None
    except ControllerGitIdentityError:
        raise
    except (OSError, RuntimeError):
        raise ControllerGitIdentityError("Cannot inspect repository config.toml") from None
    try:
        with path.open("rb") as stream:
            repair = tomllib.load(stream).get("pr-repair", {})
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        raise ControllerGitIdentityError("Unreadable or malformed repository config.toml") from None
    if not isinstance(repair, dict):
        raise ControllerGitIdentityError("Expected a [pr-repair] table in repository config.toml")
    if "git-identity" not in repair:
        return None
    section = repair["git-identity"]
    if not isinstance(section, dict) or set(section) != {"name", "email"}:
        raise ControllerGitIdentityError("[pr-repair.git-identity] requires exactly name and email")
    name, email = section["name"], section["email"]
    if not isinstance(name, str) or not name or name != name.strip() or not name.isprintable() or "<" in name or ">" in name:
        raise ControllerGitIdentityError("Invalid [pr-repair.git-identity] name")
    # GitHub bot noreply addresses include literal brackets in the local part.
    if not isinstance(email, str) or not email.isprintable() or not re.fullmatch(r"[^@<>\s.]+(?:\.[^@<>\s.]+)*@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", email):
        raise ControllerGitIdentityError("Invalid [pr-repair.git-identity] email")
    return GitCommitMetadata(name, email)


def resolve_controller_git_identity(
    repository: str,
    *,
    provider: Optional[ControllerAuthProvider] = None,
    home: Optional[Path] = None,
) -> ControllerGitIdentity:
    """Verify configured App authority and resolve its independent bot account.

    This is a publication-time gate. Startup enforcement belongs to the later
    Controller App runtime activation; this function never changes App roles,
    installation membership, global Git configuration or personal credentials.
    """
    try:
        selected = provider or select_controller_auth(repository, home=home, require_app=True)
        credential = selected.credential_for(repository, {"contents": "write"})
        if credential.mode != "app":
            raise ControllerGitIdentityError("controller_git_identity: Controller App is not configured for this repository")
        if credential.repository != repository or credential.api_origin != "https://api.github.com":
            raise ControllerGitIdentityError("controller_git_identity: repository or GitHub origin does not match")
        identity = selected.identity_for(repository)
        if identity.app_id is None or identity.app_id != credential.app_id:
            raise ControllerGitIdentityError("controller_git_identity: verified App identity and repository credential disagree")
        try:
            reviewer = load_reviewer_app_config(home=home, repo_name=repository)
        except ValueError:
            reviewer = None
        if reviewer is not None and int(reviewer.app_id) == identity.app_id:
            raise ControllerGitIdentityError("controller_git_identity: Controller App must be separate from the Reviewer App")
        account = GitHubClient(credential.token).resolve_github_account_identity(identity.login)
        proven = verified_controller_bot_identity(identity, account)
        assert proven.account_id is not None and proven.app_id is not None
        return ControllerGitIdentity(repository, proven.login, proven.account_id, proven.app_id)
    except ControllerGitIdentityError:
        raise
    except ControllerAuthError as exc:
        raise ControllerGitIdentityError(f"controller_git_identity: {exc.stage}/{exc.category}") from None
    except Exception:
        raise ControllerGitIdentityError("controller_git_identity: GitHub bot account verification is unavailable") from None
