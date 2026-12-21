"""Bounded native evidence for managed Issue and PR follow-ups.

Use #3237's authenticated history types, never its newest-turn recovery policy.
Only this adapter needs the command fields from rust-v0.175.0 item_wire.rs.
"""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

import grpc
import proto

from . import codex_exec_cloud_history as history
from .codex_exec_cloud_progress import thread_uuid

Read = Callable[[str, bytes], bytes]
_MAX_TURNS = 4
_MAX_PAGES = 6


class Command(proto.Message):
    command = proto.Field(proto.STRING, number=2)
    exit_code = proto.Field(proto.INT64, number=6, optional=True)
    id = proto.Field(proto.STRING, number=7)
    source = proto.Field(proto.INT32, number=11, optional=True)
    status = proto.Field(proto.INT32, number=12)


class CommandItem(proto.Message):
    command = proto.Field(Command, number=7)


class CommandEntry(proto.Message):
    item = proto.Field(CommandItem, number=2)


@dataclass(frozen=True)
class NativeTurn:
    request: str
    answer: str
    passed_commands: tuple[str, ...]
    refused: bool


def _turn_ids(read: Read, thread: str) -> tuple[str, ...]:
    request = history.TurnsRequest(thread_id=thread, limit=_MAX_TURNS, order=2)
    page = history.Page.deserialize(read("ListTurns", history.TurnsRequest.serialize(request)))
    if page.next_cursor or not 1 <= len(page.data.values) <= _MAX_TURNS:
        raise ValueError("Native history is incomplete or exceeds the follow-up bound")
    turns = [history.Turn.deserialize(row) for row in page.data.values]
    ids = tuple(turn.id for turn in turns)
    if len(set(ids)) != len(ids) or any(not turn.id.strip() or turn.id.strip() != turn.id or turn.status != 1 or "error" in turn for turn in turns):
        raise ValueError("Native thread has ambiguous, active or unsuccessful turns")
    return ids


def _turn(read: Read, thread: str, key: str, expected: str | None, request_sha256: str = "") -> NativeTurn | None:
    cursor = ""
    cursors: set[str] = set()
    seen: set[str] = set()
    prompt = ""
    passed = []
    refused = False
    for _ in range(_MAX_PAGES):
        request = history.ItemsRequest(thread_id=thread, turn_id=key, cursor=cursor, limit=50, order=1)
        page = history.Page.deserialize(read("ListItems", history.ItemsRequest.serialize(request)))
        rows = page.data.values
        if not 1 <= len(rows) <= request.limit or page.next_cursor in cursors:
            raise ValueError("Invalid native item page")
        for i, raw in enumerate(rows):
            entry = history.Entry.deserialize(raw)
            if entry.turn_id != key or "item" not in entry:
                raise ValueError("Native item belongs to a different turn")
            item = entry.item
            command_item = CommandEntry.deserialize(raw).item
            if "command" in command_item and ("user" in item or "agent" in item):
                raise ValueError("Ambiguous native item")
            if not prompt:
                inputs = item.user.content.values
                if "user" not in item or len(inputs) != 1 or not inputs[0].text.text:
                    raise ValueError("Missing exact native user request")
                prompt = inputs[0].text.text
                if (expected is not None and prompt != expected) or (request_sha256 and hashlib.sha256(prompt.encode()).hexdigest() != request_sha256):
                    return None
                identity = item.user.id
            elif "user" in item:
                raise ValueError("Multiple user requests in one native turn")
            elif "agent" in item:
                identity = item.agent.id
            elif "command" in command_item:
                command = command_item.command
                identity = command.id
                # Native CommandExecutionStatus 2=completed, 4=declined.
                refused |= command.status == 4
                if "AUTO_CODER_LOCAL_CHECK=" in command.command:
                    if command.status == 2 and "exit_code" in command and command.exit_code == 0 and ("source" not in command or command.source in (1, 3)):
                        passed.append(command.command)
                    else:
                        refused = True
            else:
                continue
            if not identity or identity in seen:
                raise ValueError("Missing or duplicate native item identity")
            seen.add(identity)
            if "agent" in item and "final" in item.agent.phase:
                if page.next_cursor or i != len(rows) - 1 or item.agent.phase.final != 1 or not item.agent.text.strip():
                    raise ValueError("Ambiguous native final answer")
                return NativeTurn(prompt, item.agent.text.strip(), tuple(passed), refused)
        if not page.next_cursor:
            break
        cursors.add(page.next_cursor)
        cursor = page.next_cursor
    raise ValueError("Final answer unavailable within bounded native history")


def read_history(thread: str, *, before: tuple[str, ...] = (), expected: str | None = None, retained_turn: str = "", request_sha256: str = "") -> tuple[tuple[str, ...], str, NativeTurn]:
    """Pin the original turn, a recorded continuation, or one new matching request."""
    if not thread_uuid(thread) or bool(before) != bool(expected or request_sha256) or (retained_turn and before) or (request_sha256 and expected is not None):
        raise ValueError("Missing native follow-up identity")
    try:
        metadata = history._metadata()
        options = (("grpc.enable_retries", 0), ("grpc.enable_http_proxy", 0), ("grpc.max_receive_message_length", 8 << 20))
        with grpc.secure_channel("codex-cloud-backend.chatgpt.com:443", grpc.ssl_channel_credentials(), options=options) as channel:

            def read(method: str, body: bytes) -> bytes:
                rpc = channel.unary_unary("/oaiproto.codex_app_server_backend.ThreadService/" + method)
                return rpc(body, metadata=metadata, timeout=5)

            ids = _turn_ids(read, thread)
            if not before and len(ids) >= _MAX_TURNS:
                raise ValueError("No room for fresh evidence within the turn bound")
            if request_sha256 and ids[1:] != before:
                raise ValueError("Expected exactly one new correction")
            if before and ids[-len(before) :] != before:
                raise ValueError("Prior native history changed")
            # A fresh start created the original thread. Ignore historical UI
            # items entirely. After dispatch examine only new request heads.
            candidates = ids[: -len(before)] if before else ids[-1:]
            if retained_turn:
                if retained_turn not in ids:
                    raise ValueError("Recorded continuation is absent")
                candidates = (retained_turn,)
            matches = [(key, turn) for key in candidates if (turn := _turn(read, thread, key, expected, request_sha256)) is not None]
            if len(matches) != 1 or _turn_ids(read, thread) != ids:
                raise ValueError("Missing or ambiguous matching native turn")
            key, turn = matches[0]
            return ids, key, turn
    except Exception:
        # Never surface authentication metadata, provider output or RPC details.
        raise RuntimeError("Cannot verify a unique matching native turn; check authentication, history bounds and thread activity. Do not resend.") from None
