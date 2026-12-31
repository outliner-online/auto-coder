"""Consume host-only reservations and per-phase topology proofs for continuous jobs."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .opensandbox_broker_transport import BrokerError
from .opensandbox_closed_bridge import _read_receipt

if TYPE_CHECKING:
    from .opensandbox_broker import Lease, Settings


@dataclass(frozen=True)
class AssignmentNetwork:
    network: str
    subnet: str
    broker_ip: str
    registration_sha256: str
    digest: str


def network_request(db: sqlite3.Connection, settings: Settings, label: str) -> dict[str, object]:
    row = db.execute(
        "SELECT identity,job,incarnation,json_extract(assignment,'$.digest') FROM broker_scope CROSS JOIN leases WHERE slot=1 AND label=? AND lifecycle_label='' AND repair_head=''",
        (label,),
    ).fetchone()
    if not row or not re.fullmatch("[0-9a-f]{64}", settings.closed_bridge_broker):
        raise BrokerError("Missing closed-bridge assignment identity")
    return dict(scope_sha256=hashlib.sha256(row[0].encode()).hexdigest(), job=row[1], incarnation=row[2], admission_digest=row[3], label=label, broker=settings.closed_bridge_broker, image=settings.image)


def load_network(directory: Path, expected: dict[str, object]) -> AssignmentNetwork:
    data, digest = _read_receipt(directory, "network.json")
    keys = {"network", "subnet", "broker_ip", "registration_sha256"}
    if set(data) != set(expected) | keys or any(data[key] != value for key, value in expected.items()) or not all(isinstance(value, str) for value in data.values()):
        raise BrokerError("Foreign host network reservation")
    route = AssignmentNetwork(str(data["network"]), str(data["subnet"]), str(data["broker_ip"]), str(data["registration_sha256"]), digest)
    if not all(re.fullmatch("[0-9a-f]{64}", item) for item in (route.network, route.registration_sha256)):
        raise BrokerError("Invalid host network identity")
    block = ipaddress.IPv4Network(route.subnet)
    address = ipaddress.IPv4Address(route.broker_ip)
    private = any(block.subnet_of(ipaddress.IPv4Network(cidr)) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
    if not private or str(block) != route.subnet or address not in block or address in (block.network_address, block.broadcast_address):
        raise BrokerError("Invalid host network allocation")
    return route


def assignment_network(path: Path, settings: Settings, directory: Path, *, reserve: bool = False) -> AssignmentNetwork:
    """Claim a disjoint host allocation once, then require its exact immutable bytes."""
    label = directory.name
    with sqlite3.connect(path) as db:
        if reserve:
            db.execute("BEGIN IMMEDIATE")
        expected = network_request(db, settings, label)
        route = load_network(directory, expected)
        pin = (label, route.network, route.subnet, route.registration_sha256, route.digest)
        if reserve:
            if not db.execute("SELECT 1 FROM leases WHERE label=? AND active=1 AND disposition='reserved' AND sandbox_id=''", (label,)).fetchone():
                raise BrokerError("Network reservation lost its lease")
            block = ipaddress.IPv4Network(route.subnet)
            for (subnet,) in db.execute("SELECT subnet FROM assignment_networks"):
                if block.overlaps(ipaddress.IPv4Network(subnet)):
                    raise BrokerError("Overlapping closed-bridge routes")
            try:
                db.execute("INSERT INTO assignment_networks VALUES(?,?,?,?,?,NULL)", pin)
            except sqlite3.IntegrityError as exc:
                raise BrokerError("Reused closed-bridge allocation") from exc
        elif db.execute("SELECT label,network,subnet,registration,digest FROM assignment_networks WHERE label=?", (label,)).fetchone() != pin:
            raise BrokerError("Missing or changed host network reservation")
        return route


def topology_request(db: sqlite3.Connection, lease: Lease, state: str, generation: str) -> dict[str, object]:
    original = lease.lifecycle_label or lease.label
    row = db.execute(
        "SELECT l.job,l.incarnation,json_extract(l.assignment,'$.digest'),n.digest,n.network,n.subnet "
        "FROM leases l JOIN assignment_networks n ON n.label=? JOIN leases o ON o.label=n.label "
        "WHERE l.label=? AND l.lifecycle_label=? AND l.sandbox_id=? AND o.sandbox_id=l.sandbox_id "
        "AND json_extract(l.assignment,'$.original')=o.job AND l.issue=o.issue",
        (original, lease.label, lease.lifecycle_label, lease.sandbox_id),
    ).fetchone()
    if row is None:
        raise BrokerError("Foreign network phase")
    if state == "Running" and not db.execute("SELECT 1 FROM network_phases WHERE lease=? AND generation=?", (lease.label, generation)).fetchone():
        raise BrokerError("Unrequested network generation")
    if state == "Paused" and not lease.lifecycle_label:
        authorized = db.execute("SELECT 1 FROM merge_cleanup WHERE label=? AND sandbox=? AND state='pending'", (original, lease.sandbox_id)).fetchone()
    else:
        disposition = "resume-check" if state == "Paused" else "pending"
        authorized = db.execute("SELECT 1 FROM leases WHERE label=? AND disposition=? AND active=1", (lease.label, disposition)).fetchone()
    if not authorized:
        raise BrokerError("Inactive network phase")
    return dict(label=original, sandbox=lease.sandbox_id, lease=lease.label, generation=generation, state=state, job=row[0], incarnation=row[1], admission_digest=row[2], network_sha256=row[3], network=row[4], subnet=row[5])


def verify_topology(path: Path, directory: Path, settings: Settings, lease: Lease, state: str, generation: str, receipt: dict[str, object], attachment_digest: str, phase_digest: str) -> None:
    """Check the host projection against this lease, both peers and the exact receipt bytes."""
    if not re.fullmatch("[0-9a-f]{32}", generation):
        raise BrokerError("Invalid topology generation")
    observed, digest = _read_receipt(directory, f"topology-{generation}.json")
    route = assignment_network(path, settings, directory)
    broker, peer, address = settings.closed_bridge_broker, receipt["container"], receipt["ip"]
    if not isinstance(peer, str) or peer == broker or not isinstance(address, str) or address == route.broker_ip or receipt["network"] != route.network:
        raise BrokerError("Contradictory closed-bridge peers")
    with sqlite3.connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        if state == "Paused" or lease.lifecycle_label:
            _, initial = _read_receipt(directory, f"topology-{directory.name}.json")
            if not db.execute("SELECT 1 FROM network_phases p JOIN assignment_networks n ON n.label=p.lease WHERE p.lease=? AND p.generation=p.lease AND p.digest=? AND n.container=?", (directory.name, initial, peer)).fetchone():
                raise BrokerError("Original peer topology changed")
        expected = topology_request(db, lease, state, generation)
        expected.update(attachment_sha256=attachment_digest, phase_sha256=phase_digest, members={broker: route.broker_ip, peer: address})
        if observed != expected:
            raise BrokerError("Host topology contradicts the assignment or phase")
        if state == "Running":
            pin = (lease.label, generation, digest)
            db.execute("UPDATE OR IGNORE network_phases SET digest=? WHERE lease=? AND generation=? AND digest IS NULL", (digest, lease.label, generation))
            if db.execute("SELECT * FROM network_phases WHERE lease=?", (lease.label,)).fetchone() != pin:
                raise BrokerError("Host topology proof changed or was reused")
            if db.execute("UPDATE OR IGNORE assignment_networks SET container=? WHERE label=? AND (container IS NULL OR container=?)", (peer, directory.name, peer)).rowcount != 1:
                raise BrokerError("Foreign closed-bridge peer")
