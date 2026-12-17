"""Read-only native history subset from openai/codex rust-v0.175.0.

See codex-rs/cloud-client/src/{history,history_wire,transcript_wire,item_wire,
turns_wire}.rs and app-server-client/src/cloud_backend/auth.rs. Native pages
have no thread field. The TLS RPC request scopes them to the receipt UUID.
"""

import json
import os
import re
import stat
import time
from collections.abc import Callable

import proto

from .codex_usage_checker import _codex_auth_path


class TurnsRequest(proto.Message):
    thread_id = proto.Field(proto.STRING, number=1)
    limit = proto.Field(proto.UINT32, number=3)
    order = proto.Field(proto.INT32, number=4)


class ItemsRequest(proto.Message):
    thread_id = proto.Field(proto.STRING, number=1)
    turn_id = proto.Field(proto.STRING, number=2)
    cursor = proto.Field(proto.STRING, number=3)
    limit = proto.Field(proto.UINT32, number=4)
    order = proto.Field(proto.INT32, number=5)


class Rows(proto.Message):
    values = proto.RepeatedField(proto.BYTES, number=1)


class Page(proto.Message):
    data = proto.Field(Rows, number=1)
    next_cursor = proto.Field(proto.STRING, number=2)


class Turn(proto.Message):
    error = proto.Field(proto.BYTES, number=3, optional=True)
    id = proto.Field(proto.STRING, number=4)
    status = proto.Field(proto.INT32, number=8)


class Text(proto.Message):
    text = proto.Field(proto.STRING, number=1)


class UserInput(proto.Message):
    text = proto.Field(Text, number=1)


class Input(proto.Message):
    values = proto.RepeatedField(UserInput, number=1)


class UserMessage(proto.Message):
    id = proto.Field(proto.STRING, number=3)
    content = proto.Field(Input, number=2)


class Phase(proto.Message):
    commentary = proto.Field(proto.INT32, number=1, oneof="phase")
    final = proto.Field(proto.INT32, number=2, oneof="phase")
    partial = proto.Field(proto.INT32, number=3, oneof="phase")


class AgentMessage(proto.Message):
    id = proto.Field(proto.STRING, number=2)
    phase = proto.Field(Phase, number=4)
    text = proto.Field(proto.STRING, number=6)


class Item(proto.Message):
    user = proto.Field(UserMessage, number=1, oneof="item")
    agent = proto.Field(AgentMessage, number=3, oneof="item")


class Entry(proto.Message):
    turn_id = proto.Field(proto.STRING, number=1)
    item = proto.Field(Item, number=2)


Read = Callable[[str, bytes], bytes]


def _answer(read: Read, thread: str, turn: Turn, prompt: str) -> str | None:
    """Verify the two endpoints of one completed turn in chronological order."""
    if turn.status != 1 or "error" in turn or not prompt:
        return None
    prefix: list[bytes] = []
    seen: set[str] = set()
    for order in (1, 2):
        request = ItemsRequest(thread_id=thread, turn_id=turn.id, limit=50, order=order)
        page = Page.deserialize(read("ListItems", ItemsRequest.serialize(request)))
        rows = list(page.data.values)
        if not 1 <= len(rows) <= request.limit:
            return None
        if order == 2:
            # A second independent first page must also show pagination.
            if not page.next_cursor:
                return None
            rows.reverse()
            # Only an exact, contiguous overlap can represent the same items.
            for size in range(min(len(prefix), len(rows)), 0, -1):
                if prefix[-size:] == rows[:size]:
                    rows = rows[size:]
                    break
        terminal_page = order == 2 or not page.next_cursor
        for index, row in enumerate(rows):
            entry = Entry.deserialize(row)
            if entry.turn_id != turn.id or "item" not in entry:
                return None
            item = entry.item
            first = order == 1 and index == 0
            last = terminal_page and index == len(rows) - 1
            if first:
                inputs = item.user.content.values
                if "user" not in item or len(inputs) != 1 or inputs[0].text.text != prompt:
                    return None
            elif "user" in item:
                return None
            if "user" in item or "agent" in item:
                identity = item.user.id if first else item.agent.id
                if not identity or identity in seen:
                    return None
                seen.add(identity)
            final = "agent" in item and "final" in item.agent.phase
            if final != last:
                return None
            if last:
                if item.agent.phase.final != 1:
                    return None
                return item.agent.text.strip() or None
        if terminal_page:
            return None
        prefix = rows
    return None


def _recover(read: Read, thread: str, prompt: str, resumed: bool) -> str | None:
    request = TurnsRequest.serialize(TurnsRequest(thread_id=thread, limit=4, order=2))
    candidate = ""
    for delay in (0, 5, 15):
        if delay:
            time.sleep(delay)
        page = Page.deserialize(read("ListTurns", request))
        if page.next_cursor or not 1 <= len(page.data.values) <= (4 if resumed else 1):
            return None
        turns = [Turn.deserialize(row) for row in page.data.values]
        if len({t.id for t in turns}) != len(turns) or any(not t.id.strip() or "error" in t for t in turns) or any(t.status != 1 for t in turns[1:]):
            return None
        # Descending order only selects a candidate. Never fall back to older items.
        turn = turns[0]
        if candidate and turn.id != candidate:
            return None
        candidate = turn.id
        if turn.status == 4:
            continue
        return _answer(read, thread, turn, prompt)
    return None


def _metadata() -> tuple[tuple[str, str], ...]:
    path = _codex_auth_path()
    if not path.is_absolute():
        raise ValueError
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise ValueError
        auth = json.load(stream)
    if auth.get("auth_mode", "chatgpt") != "chatgpt" or auth.get("OPENAI_API_KEY"):
        raise ValueError
    token, account = auth["tokens"]["access_token"], auth["tokens"]["account_id"]
    if not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token) or not re.fullmatch(r"[A-Za-z0-9_-]+", account):
        raise ValueError
    return (("authorization", "Bearer " + token), ("chatgpt-account-id", account))


def recover(thread: str, prompt: str, resumed: bool) -> str | None:
    import grpc

    metadata = _metadata()
    options = (("grpc.enable_retries", 0), ("grpc.enable_http_proxy", 0), ("grpc.max_receive_message_length", 8 << 20))
    with grpc.secure_channel("codex-cloud-backend.chatgpt.com:443", grpc.ssl_channel_credentials(), options=options) as channel:

        def read(method: str, body: bytes) -> bytes:
            rpc = channel.unary_unary("/oaiproto.codex_app_server_backend.ThreadService/" + method)
            return rpc(body, metadata=metadata, timeout=5)

        return _recover(read, thread, prompt, resumed)
