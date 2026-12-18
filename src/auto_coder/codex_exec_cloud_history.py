"""Shared #3237 read-only native history subset from openai/codex rust-v0.175.0.

See codex-rs/cloud-client/src/{history,history_wire,transcript_wire,item_wire,
turns_wire}.rs and app-server-client/src/cloud_backend/auth.rs. Native pages
have no thread field. The TLS RPC request scopes them to the receipt UUID.
"""

import json
import os
import re
import stat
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
