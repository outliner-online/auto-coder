"""Private readiness queries, signed projections and local admission bounds."""

from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from auto_coder.ci_ready import ReadyEvent, ReadyPage, ReadyUnavailable
from auto_coder.ci_ready_protocol import ReadyQuery, decode_reply
from auto_coder.management import ci_ready_relay
from auto_coder.worker_network_protocol import MAX_NONCES
from auto_coder.worker_supervisor_bridge import _ReplayGuard

_REPO = "example/project"
_SOURCE = "a" * 32
_FIRST = ReadyEvent(1, "evt_" + "b" * 32, "2026-12-20T06:55:40.123456Z", _REPO, 12, "c" * 40)
_SECOND = replace(_FIRST, sequence=2, event_id="evt_" + "d" * 32, head_sha="e" * 40)
_FENCE = dict(request_id="f" * 32, repository=_REPO, channel="beta", process_run_id="process1", deployment_generation="generation1")
_IDENTITY = dict(_FENCE, schema_version=1, source_id=_SOURCE)
_READ = ReadyQuery("read", _SOURCE, limit=2)
_PAGE = dict(_IDENTITY, operation="read", watermark=3, events=[asdict(_FIRST), asdict(_SECOND)])


@pytest.mark.parametrize(
    "params",
    [
        {"process_run_id": "other"},
        {"deployment_generation": "old"},
        {"repository": "another/repo"},
        {"request_id": "b" * 32},
        {"channel": "release"},
        {"source_id": "0" * 32},
        {"schema_version": True},
        {"operation": "watermark"},
        {"watermark": False},
        {"watermark": 1},
        {"watermark": 2**63},
        {"events": []},
        {"events": [asdict(_FIRST)]},
        {"events": [asdict(_SECOND), asdict(_FIRST)]},
        {"events": [asdict(_FIRST), asdict(replace(_SECOND, sequence=3))]},
        {"events": [asdict(_FIRST), asdict(replace(_SECOND, event_id=_FIRST.event_id))]},
        {"events": [asdict(_FIRST), asdict(replace(_SECOND, head_sha=_FIRST.head_sha))]},
        {"events": [asdict(_FIRST), asdict(_SECOND), asdict(_SECOND)]},
        {"untrusted": "payload"},
    ],
)
def test_unbound_discontinuous_or_truncated_pages_are_never_a_cursor(params):
    assert decode_reply(_PAGE, _READ, **_FENCE).result == ReadyPage(_SOURCE, 3, (_FIRST, _SECOND))
    with pytest.raises(ValueError):
        decode_reply(dict(_PAGE, **params), _READ, **_FENCE)


@pytest.mark.parametrize(
    "changes",
    [
        {"pr_number": True},
        {"pr_number": -1},
        {"sequence": True},
        {"event_id": "unrelated"},
        {"occurred_at": "2026-02-30T00:00:00Z"},
        {"occurred_at": "2026-12-20T06:55:40"},
        {"repository": "example/other"},
        {"head_sha": "a" * 7},
        {"head_sha": "a" * 64},
        {"head_sha": "f" * 40 + "&worker=other"},
    ],
)
def test_confirmation_requires_the_entire_current_event(changes):
    confirmation = ReadyQuery("current", _SOURCE, event=_FIRST)
    path = confirmation.path(_REPO)
    assert ReadyQuery.parse(path.split("?")[1], _REPO) == confirmation
    assert "repository" not in path
    reply = dict(_IDENTITY, operation="current", current=True, event=asdict(_FIRST))
    assert decode_reply(reply, confirmation, **_FENCE).result is True
    forged = replace(_FIRST, **changes)
    with pytest.raises(ValueError):
        ReadyQuery("current", _SOURCE, event=forged).path(_REPO)
    for invalid in (dict(reply, event=asdict(forged)), dict(reply, event=asdict(_SECOND)), dict(reply, current=1)):
        with pytest.raises(ValueError):
            decode_reply(invalid, confirmation, **_FENCE)


def test_empty_page_needs_an_exact_tail_and_no_rollback():
    request = ReadyQuery("read", _SOURCE, after=4)
    empty = dict(_PAGE, watermark=4, events=[])
    assert decode_reply(empty, request, **_FENCE).result == ReadyPage(_SOURCE, 4, ())
    for watermark in (3, 5):
        with pytest.raises(ValueError):
            decode_reply(dict(empty, watermark=watermark), request, **_FENCE)


def test_relay_reserves_nonce_capacity_for_operations_and_bounds_bursts(monkeypatch):
    guard = _ReplayGuard()
    assert guard.accept("0" * 32, ready=True)
    assert not guard.accept("0" * 32)
    for index in range(1, MAX_NONCES * 3 // 4):
        assert guard.accept(f"{index:032x}", ready=True)
    assert not guard.accept("f" * 32, ready=True)
    assert guard.accept("f" * 32)
    elapsed = [0.0]

    def pause(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(ci_ready_relay, "time", SimpleNamespace(monotonic=lambda: elapsed[0], sleep=pause))
    lane = ci_ready_relay._Lane()
    for _ in range(12):
        with lane.acquire():
            pass
    assert elapsed[0] == 1.0


def test_specification_confirmation_is_closed_and_binds_every_field():
    from auto_coder.ci_ready import SpecificationEvent

    event = SpecificationEvent(**asdict(_FIRST), kind="spec_pr.created", specification_repository="example/project-spec", issues=(4, 9))
    query = ReadyQuery("current", _SOURCE, event=event)
    assert ReadyQuery.parse(query.path(_REPO).split("?")[1], _REPO) == query
    reply = dict(_IDENTITY, operation="current", current=True, event=asdict(event))
    assert decode_reply(reply, query, **_FENCE).result is True
    for change in ({"issues": [9]}, {"issues": [True]}, {"issues": []}, {"issues": [9, 9]}, {"kind": "spec_pr.updated"}, {"specification_repository": "other/spec"}, {"kind": "cleanup"}, {"private": 1}, {"specification_repository": _REPO}):
        with pytest.raises(ValueError):
            decode_reply(dict(reply, event=dict(asdict(event), **change)), query, **_FENCE)
    largest = replace(event, sequence=2**63 - 1, pr_number=2**63 - 1, specification_repository="a" * 39 + "/" + "b" * 100, issues=tuple(range(100, 240)))
    longest = ReadyQuery("current", _SOURCE, event=largest)
    assert ReadyQuery.parse(longest.path(_REPO).split("?")[1], _REPO) == longest
