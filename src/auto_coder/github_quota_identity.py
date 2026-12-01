"""Memory-only attribution of observed GitHub requests to rate-limit owners.

These labels describe telemetry. They never authorize requests or supply credentials.
"""

from __future__ import annotations

import hashlib
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, replace

import httpx


@dataclass(frozen=True)
class GitHubQuotaIdentity:
    quota_key: str = "unknown"
    credential_role: str = "unknown"
    auth_kind: str = "unknown"
    app_id: int | None = None
    installation_id: int | None = None
    account_id: int | None = None
    attribution: str = "unknown"


_MAX_CREDENTIALS = 4096
_lock = threading.Lock()
_registry: OrderedDict[tuple[str, str, int | None, bytes], GitHubQuotaIdentity] = OrderedDict()


def _credential_key(token: str, api_origin: str) -> tuple[str, str, int | None, bytes]:
    origin = httpx.URL(api_origin)
    return origin.scheme, origin.host, origin.port, hashlib.sha256(token.encode("utf-8")).digest()


def _token(authorization_header: str) -> str:
    parts = authorization_header.split(None, 1)
    if len(parts) == 2 and parts[0].lower() in ("bearer", "token"):
        return parts[1].strip()
    return authorization_header


def _remember(key: tuple[str, str, int | None, bytes], identity: GitHubQuotaIdentity) -> None:
    _registry[key] = identity
    _registry.move_to_end(key)
    while len(_registry) > _MAX_CREDENTIALS:
        _registry.popitem(last=False)


def register_quota_identity(token: str, identity: GitHubQuotaIdentity, api_origin: str = "https://api.github.com") -> None:
    """Remember an observed owner without retaining raw credentials or doing I/O."""
    if not token:
        return
    try:
        key = _credential_key(token, api_origin)
        with _lock:
            _remember(key, identity)
    except Exception:
        # Optional attribution cannot change authentication or request delivery.
        return


def quota_identity_for(authorization_header: str | None, api_origin: str = "https://api.github.com") -> GitHubQuotaIdentity:
    """Return known attribution, or a local opaque label for an unknown credential."""
    if not authorization_header:
        # No external address lookup is performed; this is not a proven IP bucket.
        return GitHubQuotaIdentity(quota_key="unauthenticated", auth_kind="none", attribution="unauthenticated")
    try:
        key = _credential_key(_token(authorization_header), api_origin)
        with _lock:
            identity = _registry.get(key)
            if identity is None:
                identity = GitHubQuotaIdentity(quota_key=f"unknown:{uuid.uuid4().hex}")
            _remember(key, identity)
            return identity
    except Exception:
        return GitHubQuotaIdentity()


def observe_user_identity(authorization_header: str | None, api_origin: str, account_id: object) -> GitHubQuotaIdentity:
    """Bind an already received, validated GET /user result without another API call."""
    identity = quota_identity_for(authorization_header, api_origin)
    if not authorization_header or type(account_id) is not int or account_id <= 0:
        return identity
    role = identity.credential_role if identity.credential_role != "unknown" else "personal"
    identity = GitHubQuotaIdentity(quota_key=f"user:{account_id}", credential_role=role, auth_kind="user", account_id=account_id, attribution="known")
    register_quota_identity(_token(authorization_header), identity, api_origin)
    return identity


def register_app_quota_identity(token: str, app_id: int | str, credential_role: str, api_origin: str, installation_id: int | None = None) -> None:
    """Record provider-owned App metadata; malformed diagnostic input is ignored."""
    try:
        numeric_app_id = int(app_id)
        if isinstance(app_id, bool) or numeric_app_id <= 0:
            return
        if installation_id is None:
            identity = GitHubQuotaIdentity(quota_key=f"app_jwt:{numeric_app_id}", credential_role=credential_role, auth_kind="app_jwt", app_id=numeric_app_id, attribution="known")
        elif type(installation_id) is int and installation_id > 0:
            identity = GitHubQuotaIdentity(quota_key=f"app_installation:{numeric_app_id}:{installation_id}", credential_role=credential_role, auth_kind="app_installation", app_id=numeric_app_id, installation_id=installation_id, attribution="known")
        else:
            return
        register_quota_identity(token, identity, api_origin)
    except Exception:
        return


def register_credential_role(token: str, credential_role: str, api_origin: str) -> None:
    """Attach a caller role without inventing an owner for an unresolved token."""
    identity = quota_identity_for(f"Bearer {token}", api_origin)
    register_quota_identity(token, replace(identity, credential_role=credential_role), api_origin)
