"""Operator admission for the development broker's isolated data plane."""

import hashlib
import ipaddress
import json
import os
import re
import stat
from pathlib import Path

from .opensandbox_broker_transport import BrokerError, SandboxAPI, object_response


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise BrokerError("Duplicate closed-bridge evidence fields")
    return result


def _read_receipt(directory: Path, name: str) -> tuple[dict[str, object], str]:
    if not directory.is_absolute() or directory.resolve() != directory:
        raise BrokerError("Invalid closed-bridge operator directory")
    for parent in (directory, *directory.parents):
        info = parent.stat()
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
            raise BrokerError("Closed-bridge receipt path is not operator controlled")
    with os.fdopen(os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            raise BrokerError("Closed-bridge receipt is not operator controlled")
        raw = stream.read(8193)
    if len(raw) > 8192:
        raise BrokerError("Closed-bridge receipt exceeds its limit")
    return object_response(json.loads(raw, object_pairs_hook=_unique_fields)), hashlib.sha256(raw).hexdigest()


def load_attachment(directory: Path, network: str, subnet: str) -> tuple[dict[str, object], str]:
    receipt, digest = _read_receipt(directory, "attachment.json")
    if set(receipt) != {"sandbox", "label", "image", "created_at", "container", "network", "ip", "isolated"}:
        raise BrokerError("Unexpected closed-bridge receipt fields")
    if receipt["network"] != network or receipt["isolated"] is not True or not re.fullmatch(r"[0-9a-f]{64}", str(receipt["container"])):
        raise BrokerError("Closed-bridge containment evidence is incomplete")
    address = ipaddress.IPv4Address(str(receipt["ip"]))
    block = ipaddress.IPv4Network(subnet)
    private = any(block.subnet_of(ipaddress.IPv4Network(cidr)) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    if not private or address not in block or address in {block.network_address, block.broadcast_address}:
        raise BrokerError("Closed-bridge address is outside the operator subnet")
    return receipt, digest


def load_repair_attachment(directory: Path, original: dict[str, object], original_digest: str, lease: str, generation: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", generation):
        raise BrokerError("Invalid repair attestation generation")
    observed, digest = _read_receipt(directory, f"repair-{generation}.json")
    expected = {
        **original,
        "repair_lease": lease,
        "repair_generation": generation,
        "original_digest": original_digest,
        "loopback_checks_passed": True,
    }
    if observed != expected or observed.get("loopback_checks_passed") is not True or observed.get("isolated") is not True:
        raise BrokerError("Repair attestation contradicts its generation or original attachment")
    return digest


async def verify_attachment(lifecycle: SandboxAPI, receipt: dict[str, object], identifier: str, label: str, image: str, state: str) -> str:
    value = await lifecycle._json("GET", "/" + identifier, 200)
    created_at = value.get("createdAt")
    if (
        not isinstance(created_at, str)
        or not created_at
        or (receipt["sandbox"], receipt["label"], receipt["image"], receipt["created_at"]) != (identifier, label, image, created_at)
        or value.get("id") != identifier
        or object_response(value.get("metadata")).get("autocoder-lease") != label
        or object_response(value.get("image")).get("uri") != image
        or object_response(value.get("status")).get("state") != state
    ):
        raise BrokerError("Closed-bridge receipt contradicts authenticated lifecycle identity")
    return str(receipt["ip"])
