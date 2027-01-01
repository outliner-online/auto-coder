"""Narrow MCP Events adapter for the stateless management JSON transport."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from anyio import CapacityLimiter, to_thread
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .event_callback import CallbackEndpointError
from .event_subscriptions import EVENT_NAME, TARGET_PATTERN, SubscriptionService
from .oauth_grants import AuthenticatedGrant, InvalidRequest, Unavailable

_PR_FIELDS = {
    "repository": {"type": "string", "minLength": 1},
    "pr_number": {"type": "integer", "minimum": 1},
    "head_sha": {"type": "string", "pattern": "^[a-f0-9]{40}$"},
}
_SPEC_FIELDS = {
    **_PR_FIELDS,
    "kind": {"enum": ["spec_pr.created", "spec_pr.updated"]},
    "specification_repository": {"type": "string", "minLength": 1},
    "issues": {"type": "array", "items": {"type": "integer", "minimum": 1}, "minItems": 1, "uniqueItems": True},
}
_EVENT = {
    "name": EVENT_NAME,
    "description": "Without kind, required product CI passed. Explicitly authorized target-wide subscriptions may also receive spec_pr.created or spec_pr.updated for the paired specification PR. These are not CI verdicts. Recheck the native head before review.",
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {"target_id": {"type": "string", "pattern": "^" + TARGET_PATTERN + "$"}, "pr_number": {"type": "integer", "minimum": 1}},
        "required": ["target_id"],
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "oneOf": [{"properties": fields, "required": list(fields), "additionalProperties": False} for fields in (_PR_FIELDS, _SPEC_FIELDS)],
    },
}
_METHODS = ("events/list", "events/subscribe", "events/unsubscribe")
_SINGLE_HEADERS = {b"authorization", b"content-type", b"host", b"origin", b"mcp-protocol-version"}


def _dispatch(service: SubscriptionService, grant: AuthenticatedGrant, method: str, params: object) -> dict[str, object]:
    if not isinstance(params, dict):
        raise InvalidRequest()
    if method == "events/list":
        if set(params) - {"cursor"} or params.get("cursor") is not None:
            raise InvalidRequest()
        return {"events": [_EVENT] if service.discover(grant) else []}
    subscribe = method == "events/subscribe"
    allowed = {"name", "arguments", "delivery"}
    if subscribe:
        allowed.update(("cursor", "ttlMs"))
    if set(params) - allowed or params.get("name") != EVENT_NAME or params.get("cursor") is not None:
        raise InvalidRequest()
    delivery = params.get("delivery")
    keys = {"mode", "url", "secret"} if subscribe else {"mode", "url"}
    if not isinstance(delivery, dict) or set(delivery) != keys or delivery.get("mode") != "webhook" or not isinstance(delivery.get("url"), str):
        raise InvalidRequest()
    args = params.get("arguments")
    if not subscribe:
        service.unsubscribe(grant, EVENT_NAME, args, delivery["url"])
        return {}
    if not isinstance(delivery["secret"], str):
        raise InvalidRequest()
    item = service.subscribe(grant, EVENT_NAME, args, delivery["url"], delivery["secret"], params.get("ttlMs"))
    expiration = datetime.fromtimestamp(item.expires_at, timezone.utc).isoformat().replace("+00:00", "Z")
    return {"id": item.subscription_id, "refreshBefore": expiration, "cursor": None, "truncated": False}


class EventMethods:
    """Keep the SDK's bearer, Host, Origin, media and version checks on every call."""

    def __init__(self, service: SubscriptionService | None) -> None:
        self.service = service
        # Do not consume the ordinary management tool pool with callback waits.
        self.limiter = CapacityLimiter(4)

    async def handle(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send, grant: AuthenticatedGrant, request: dict[str, object]) -> None:
        # ResourceAdmission and the SDK must see the same identity and origin.
        # A repeated field could otherwise be read as first or last value.
        unique = [key.lower() for key, _ in scope["headers"] if key.lower() in _SINGLE_HEADERS]
        if len(unique) != len(set(unique)):
            await JSONResponse({"error": "invalid_request"}, status_code=400)(scope, receive, send)
            return
        initialize = request["method"] == "initialize"
        messages: list[Message] = []

        async def capture(message: Message) -> None:
            messages.append(message)

        if initialize:
            await app(scope, receive, capture)
        else:
            # The pinned SDK's closed ClientRequest union rejects events/*.
            # Pass a side-effect-free ping through this same stateless SDK
            # application. No callback URL or HMAC key enters SDK diagnostics.
            # A response other than a successful ping cannot admit a method.
            ping = b'{"jsonrpc":"2.0","id":1,"method":"ping"}'
            headers = [(key, value) for key, value in scope["headers"] if key.lower() != b"content-length"]
            headers.append((b"content-length", str(len(ping)).encode()))

            async def read_ping() -> Message:
                return {"type": "http.request", "body": ping, "more_body": False}

            await app(dict(scope, headers=headers), read_ping, capture)

        result = None
        if messages and messages[0].get("status") == 200:
            content = b"".join(item.get("body", b"") for item in messages if item["type"] == "http.response.body")
            try:
                result = json.loads(content)
            except (ValueError, UnicodeError):
                pass
            if not initialize and result != {"jsonrpc": "2.0", "id": 1, "result": {}}:
                raise Unavailable()
        if not isinstance(result, dict) or not isinstance(result.get("result"), dict) or result.get("jsonrpc") != "2.0":
            for message in messages:
                await send(message)
            return

        if initialize:
            capabilities = result["result"].get("capabilities")
            if self.service is not None and isinstance(capabilities, dict):
                try:
                    if await to_thread.run_sync(self.service.discover, grant, limiter=self.limiter):
                        capabilities["events"] = {}
                except Unavailable:
                    # Loss of an optional event store cannot remove tools.
                    pass
        else:
            result = await self._event_response(grant, request)

        response = JSONResponse(result)
        for key, value in messages[0]["headers"]:
            if key.lower() not in (b"content-type", b"content-length"):
                response.raw_headers.append((key, value))
        await response(scope, receive, send)

    async def _event_response(self, grant: AuthenticatedGrant, request: dict[str, object]) -> dict[str, object]:
        identifier = request.get("id")
        method = request["method"]
        # Reject lone UTF-16 surrogates before a callback. The JSON response
        # encoder must be able to preserve the original request identifier.
        valid_id = type(identifier) is int or (isinstance(identifier, str) and not re.search(r"[\ud800-\udfff]", identifier))
        if not valid_id or request.get("jsonrpc") != "2.0" or set(request) - {"id", "jsonrpc", "method", "params"}:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        envelope: dict[str, object] = {"jsonrpc": "2.0", "id": identifier}
        if self.service is None or not isinstance(method, str) or method not in _METHODS:
            return {**envelope, "error": {"code": -32601, "message": "Method not found"}}
        try:
            payload = await to_thread.run_sync(_dispatch, self.service, grant, method, request.get("params", {}), limiter=self.limiter)
            return {**envelope, "result": payload}
        except InvalidRequest:
            return {**envelope, "error": {"code": -32602, "message": "Invalid params"}}
        except CallbackEndpointError as exc:
            return {**envelope, "error": {"code": exc.code, "message": "CallbackEndpointError", "data": {"reason": exc.reason}}}
