"""Read additional OpenSandbox network assignments from the local host."""

import json
import os
import select
import socket
import stat
import struct
import sys
import time
from pathlib import Path

ENDPOINT = Path("/run/auto-coder-capacity.sock")
TIMEOUT = 3.0
# Disjoint /29s can span all three RFC 1918 ranges across extensions.
MAX_SLOTS = sum(1 << (29 - prefix) for prefix in (8, 12, 16))


def _exchange(fd: int, deadline: float) -> int | None:
    """Use a fresh challenge even on a supervisor-supplied connected socket."""
    if not stat.S_ISSOCK(os.fstat(fd).st_mode):
        return None
    nonce = os.urandom(32)
    request = b"AC-capacity-v1 " + nonce
    os.set_blocking(fd, False)
    if os.write(fd, request) != len(request):
        return None
    if not select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
        return None
    # One sequenced packet. Leave room to detect an overlong reply.
    reply = os.read(fd, 37)
    if time.monotonic() >= deadline or len(reply) != 36 or reply[:32] != nonce:
        return None
    remaining = int.from_bytes(reply[32:], "big")
    return remaining if remaining <= MAX_SLOTS else None


def additional_assignments(*, connected_fd: int | None = None) -> int | None:
    """Return a point-in-time network count. None means no trustworthy answer."""
    deadline = time.monotonic() + TIMEOUT
    try:
        if connected_fd is not None:
            return _exchange(connected_fd, deadline)
        info = ENDPOINT.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o007:
            return None
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as connection:
            connection.settimeout(TIMEOUT)
            connection.connect(str(ENDPOINT))
            _, uid, _ = struct.unpack("iII", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if uid != 0:
                return None
            return _exchange(connection.fileno(), deadline)
    except (OSError, ValueError, AttributeError):
        return None


def main() -> int:
    """The default CLI connects directly. A trusted supervisor may pass fd 0."""
    if sys.argv[1:] == ["--connected"]:
        remaining = additional_assignments(connected_fd=0)
    elif len(sys.argv) == 1:
        remaining = additional_assignments()
    else:
        remaining = None
    known = remaining is not None
    print(json.dumps({"status": "known" if known else "unknown", "additional_assignments": remaining}, separators=(",", ":")))
    return 0 if known else 1


if __name__ == "__main__":
    sys.exit(main())
