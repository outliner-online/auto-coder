#!/usr/bin/env python3
"""Inert offline CLI receiver: record stdin/argv and return a supplied verdict."""

import json
import os
import socket
import sys
from pathlib import Path


def no_network(*_args, **_kwargs):
    raise AssertionError("Network disabled in specification review receiver")


socket.socket.connect = no_network
socket.create_connection = no_network
if sys.argv[1:] == ["--version"]:
    print("inert-specification-receiver 1")
    sys.exit(0)
root = Path(os.environ["SPEC_RECEIVER_ROOT"])
record = Path(os.environ.get("TMPDIR", str(root)))
payload = sys.stdin.buffer.read()
with (record / "invocations.jsonl").open("a") as stream:
    stream.write(json.dumps(sys.argv[1:]) + "\n")
(record / "input.bin").write_bytes(payload)
mode = os.environ.get("SPEC_RECEIVER_MODE", "success")
if mode == "failure":
    print("inert receiver delivery failure", file=sys.stderr)
    sys.exit(1)
if mode == "quota":
    print("rate limit", file=sys.stderr)
    sys.exit(1)
response = (root / "response.json").read_text()
if "--output-last-message" in sys.argv:
    Path(sys.argv[sys.argv.index("--output-last-message") + 1]).write_text(response)
else:
    print(response)
