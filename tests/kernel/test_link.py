"""M5a: the sender side of the Desktop ↔ Core link — nothing is lost, nothing is dispatched twice."""

from __future__ import annotations

from pathlib import Path

import pytest
from ace_kernel.db import Database
from ace_kernel.link import Outbox
from ace_kernel.sync import SessionLedger
from ace_protocol.wire import dump_json


def _error(code: str) -> dict[str, object]:
    return {"code": code, "message_de": f"Test {code}", "retryable": True}


def _outbox(db: Database | None = None) -> Outbox:
    return Outbox(db or Database(), sender="desktop-noah")


def test_only_valid_payloads_of_known_kinds_are_stored() -> None:
    box = _outbox()
    with pytest.raises(ValueError):
        box.put("core", "gibt-es-nicht", _error("A"))
    with pytest.raises(ValueError):
        box.put("core", "error", {"code": "A"})  # message_de and retryable missing
    assert box.pending("core") == 0


def test_a_session_numbers_its_messages_in_order_and_sends_each_once() -> None:
    box = _outbox()
    for code in ("A", "B", "C"):
        box.put("core", "error", _error(code))
    batch = box.next_batch("core", "sess-1", next_seq=0)
    assert [e.seq for e in batch] == [0, 1, 2]
    assert [e.payload.code for e in batch] == ["A", "B", "C"]  # type: ignore[union-attr]
    assert {e.session_id for e in batch} == {"sess-1"}
    assert box.next_batch("core", "sess-1", next_seq=3) == []  # in flight, not sent twice
    box.put("core", "error", _error("D"))
    assert [e.seq for e in box.next_batch("core", "sess-1", next_seq=3)] == [3]


def test_acknowledged_messages_are_forgotten_the_rest_stays() -> None:
    box = _outbox()
    for code in ("A", "B", "C"):
        box.put("core", "error", _error(code))
    box.next_batch("core", "sess-1", next_seq=0)
    assert box.acknowledged("core", "sess-1", acked_seq=1) == 2
    assert box.pending("core") == 1
    assert box.acknowledged("core", "other-session", acked_seq=99) == 0  # an ack of another session


def test_a_new_session_resends_everything_unacknowledged_with_fresh_numbers() -> None:
    box = _outbox()
    for code in ("A", "B", "C"):
        box.put("core", "error", _error(code))
    box.next_batch("core", "sess-1", next_seq=0)
    box.acknowledged("core", "sess-1", acked_seq=0)  # only A arrived, then the connection dropped
    resent = box.next_batch("core", "sess-2", next_seq=0)
    assert [(e.payload.code, e.seq) for e in resent] == [("B", 0), ("C", 1)]  # type: ignore[union-attr]


def test_the_outbox_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "desktop.db"
    first = Database(path)
    _outbox(first).put("core", "error", _error("A"))
    first.close()
    again = _outbox(Database(path))
    assert again.pending("core") == 1
    assert [e.payload.code for e in again.next_batch("core", "sess-9", 0)] == ["A"]  # type: ignore[union-attr]


def test_messages_for_one_peer_never_go_to_another() -> None:
    box = _outbox()
    box.put("core", "error", _error("A"))
    assert box.next_batch("hud", "sess-1", 0) == []


def test_round_trip_through_the_receivers_ingress_gate() -> None:
    """Sender outbox → wire → SessionLedger.accept → cumulative ack → outbox forgets. A drop in the middle
    and a reconnect deliver every message exactly once to the handler."""
    box = _outbox()
    ledger = SessionLedger(Database())
    for code in ("A", "B", "C"):
        box.put("core", "error", _error(code))
    dispatched: list[str] = []

    wire = box.next_batch("core", "sess-1", 0)
    for envelope in wire[:2]:  # C is lost on the way
        status, accepted = ledger.accept(dump_json(envelope), recipient="core")
        assert status == "accepted" and accepted is not None
        dispatched.append(accepted.payload.code)  # type: ignore[union-attr]
    ack = ledger.ack("desktop-noah", "sess-1")
    assert ack == {"session_id": "sess-1", "acked_seq": 1}
    box.acknowledged("core", ack["session_id"], ack["acked_seq"])

    for envelope in box.next_batch("core", "sess-2", 0):  # reconnect
        status, accepted = ledger.accept(dump_json(envelope), recipient="core")
        if accepted is not None:
            dispatched.append(accepted.payload.code)  # type: ignore[union-attr]
    assert dispatched == ["A", "B", "C"]
    ack2 = ledger.ack("desktop-noah", "sess-2")
    assert ack2 == {"session_id": "sess-2", "acked_seq": 0}
    box.acknowledged("core", "sess-2", ack2["acked_seq"])
    assert box.pending("core") == 0
