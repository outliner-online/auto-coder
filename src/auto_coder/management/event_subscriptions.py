"""Verified, revocable, forward-only subscriptions on management's read scope."""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

from auto_coder.operating_policy import ActionClass

from .action_scopes import READ_SCOPE, AcceptedAuthority, PendingAuthorityStatus
from .event_callback import MAX_ROTATION_SECONDS, validate_callback_url, validate_signing_secret
from .event_subscription_store import DeliverySubscription, StoredSubscription, Subscription, SubscriptionStore
from .mcp_runtime_tools import ManagementRuntime, ResolvedWorker
from .oauth_grants import AuthenticatedGrant, Denied, InvalidGrant, InvalidRequest, OAuthError, Unavailable

EVENT_NAME = "pr.ci_ready"
DEFAULT_TTL_MS = 3_600_000
MAX_TTL_MS = 86_400_000
TARGET_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"


class CallbackVerifier(Protocol):
    def verify(self, callback_url: str, secret: str, subscription_id: str, *, principal: str = "") -> None: ...


def _filters(name: str, arguments: object) -> tuple[str, int | None]:
    if name != EVENT_NAME or not isinstance(arguments, dict) or set(arguments) - {"target_id", "pr_number"}:
        raise InvalidRequest()
    target = arguments.get("target_id")
    number = arguments.get("pr_number")
    if not isinstance(target, str) or not re.fullmatch(TARGET_PATTERN, target):
        raise InvalidRequest()
    if "pr_number" in arguments and (type(number) is not int or number <= 0):
        raise InvalidRequest()
    return target, number


class SubscriptionService:
    """All external verification and identity checks run outside SQLite transactions."""

    def __init__(self, runtime: ManagementRuntime, transport: CallbackVerifier, watermark: Callable[[str], str], available: Callable[[str], bool]) -> None:
        self.runtime = runtime
        self.transport = transport
        self._watermark = watermark
        self._available = available
        self.grants = runtime.grants
        self.clock = self.grants.clock
        oauth = runtime.settings.oauth
        self.store = SubscriptionStore(runtime.settings.state_root, oauth.canonical_issuer, oauth.firebase_project_id, self.clock)

    def targets(self) -> tuple[str, ...]:
        """Configured aliases only. This method never contacts a worker."""
        return tuple(sorted(self.runtime.clients))

    def _owner(self, grant: AuthenticatedGrant) -> AcceptedAuthority:
        if READ_SCOPE not in grant.scopes or not self.clock() < grant.expires_at:
            raise InvalidGrant()
        # Never retain operation or deployment authority with a subscription.
        return replace(self.grants.accepted_authority(grant), accepted_scopes=(READ_SCOPE,))

    def _target(self, target: str) -> tuple[str, str]:
        resolved = self.runtime._resolve(target, ActionClass.INSPECT)
        if not isinstance(resolved, ResolvedWorker):
            if resolved["status"] == "UNAVAILABLE":
                raise Unavailable()
            raise Denied()
        try:
            if self._available(target) is not True:
                raise Unavailable()
        except Exception:
            raise Unavailable() from None
        config = resolved.client.config
        return config.repository, config.binding_digest

    def _current(self, owner: AcceptedAuthority, target: str, binding: tuple[str, str]) -> float:
        expires = self.grants.recheck_reader_grant(owner)
        if self._target(target) != binding:
            raise Denied()
        return expires

    def discover(self, grant: AuthenticatedGrant) -> bool:
        """Gate advertisement on a readable store and an inspectable enabled target."""
        self.grants.recheck_reader_grant(self._owner(grant))
        for target in self.targets():
            try:
                self._target(target)
            except (Denied, Unavailable):
                continue
            self.store.active(target, "", 1)
            return True
        return False

    def subscribe(self, grant: AuthenticatedGrant, name: str, arguments: object, callback_url: str, secret: str, ttl_ms: int | None = None) -> Subscription:
        target, number = _filters(name, arguments)
        if ttl_ms is not None and (type(ttl_ms) is not int or ttl_ms <= 0):
            raise InvalidRequest()
        lifetime = min(ttl_ms or DEFAULT_TTL_MS, MAX_TTL_MS) / 1000
        validate_callback_url(callback_url)
        validate_signing_secret(secret)
        owner = self._owner(grant)
        identity, principal = self.store.identity(owner, name, target, number, callback_url)
        binding = self._target(target)
        self._current(owner, target, binding)
        revision, existing = self.store.read(identity, reserve=True)
        if existing is not None and (existing.delivery.repository, existing.binding) != binding:
            raise Denied()
        if not self.clock() < grant.expires_at:
            raise InvalidGrant()
        self.transport.verify(callback_url, secret, identity, principal=principal)

        # A removal while the challenge was in flight must also prevent a
        # needless worker read. The final update checks the revision again.
        observed, current = self.store.read(identity)
        if observed != revision and current is None:
            raise Unavailable()
        old = existing.delivery if existing and existing.delivery.expires_at > self.clock() else None
        if old is not None:
            watermark = old.watermark
        else:
            self._current(owner, target, binding)
            try:
                watermark = self._watermark(target)
            except Exception:
                raise Unavailable() from None
            if not isinstance(watermark, str) or not re.fullmatch(r"[0-9a-f]{32}:(0|[1-9][0-9]{0,18})", watermark):
                raise Unavailable()
        deadline = self._current(owner, target, binding)
        now = self.clock()
        if not now < grant.expires_at:
            raise InvalidGrant()
        expires = min(now + lifetime, deadline)
        previous, previous_until = None, None
        if old is not None:
            if secret != old.secret:
                previous, previous_until = old.secret, min(now + MAX_ROTATION_SECONDS, old.expires_at, expires)
            elif old.previous_until and old.previous_until > now:
                previous, previous_until = old.previous_secret, min(old.previous_until, expires)
        active = DeliverySubscription(identity, revision + 1, old.activation_id if old else secrets.token_hex(16), target, binding[0], number, watermark, expires, callback_url, secret, previous, previous_until)
        return self.store.activate(StoredSubscription(active, owner, binding[1]), preserve_until=old.expires_at if old else None, lifetime=lifetime, grant_deadline=deadline)

    def unsubscribe(self, grant: AuthenticatedGrant, name: str, arguments: object, callback_url: str) -> None:
        target, number = _filters(name, arguments)
        validate_callback_url(callback_url)
        owner = self._owner(grant)
        self.grants.recheck_reader_grant(owner)
        # Removal is safe even after the target has been retired or remapped.
        identity, _ = self.store.identity(owner, name, target, number, callback_url)
        self.store.remove(identity)

    def active(self, target_id: str, *, after: str = "", limit: int = 100) -> tuple[Subscription, ...]:
        """Page unexpired descriptors. Only authorize() may release delivery keys."""
        return self.store.active(target_id, after, limit)

    def may_read_decisions(self, sub: Subscription) -> bool:
        """Skip private reads for locally revoked or remapped subscriptions.

        This prefilter never authorizes a send. Only authorize() rechecks the
        external account and releases a signing key.
        """
        try:
            revision, record = self.store.read(sub.subscription_id)
            if revision != sub.revision or record is None or record.descriptor() != sub:
                return False
            if self._target(sub.target_id) != (sub.repository, record.binding):
                return False
            return self.grants.check_pending_authority(record.owner, (READ_SCOPE,)).status is PendingAuthorityStatus.PERMITTED
        except OAuthError:
            return False

    def authorize(self, subscription_id: str, revision: int) -> DeliverySubscription | None:
        """Recheck the original authority and exact revision immediately before a send."""
        observed, record = self.store.read(subscription_id)
        if record is None or type(revision) is not int or observed != revision:
            return None
        item = record.delivery
        expected, _ = self.store.identity(record.owner, EVENT_NAME, item.target_id, item.pr_number, item.callback_url)
        if expected != subscription_id:
            raise Unavailable()
        try:
            deadline = self._current(record.owner, item.target_id, (item.repository, record.binding))
        except Unavailable:
            raise
        except OAuthError:
            return None
        # Never release keys read before a blocking identity check without
        # proving that removal or refresh did not win during the check.
        if self.store.read(subscription_id) != (revision, record) or not self.clock() < deadline:
            return None
        if item.previous_until is not None and item.previous_until <= self.clock():
            return replace(item, previous_secret=None, previous_until=None)
        return item

    def remove_if_current(self, subscription_id: str, revision: int) -> bool:
        if type(revision) is not int or revision <= 0:
            return False
        return self.store.remove(subscription_id, revision)
