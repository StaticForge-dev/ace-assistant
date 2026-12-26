"""Audit log: hash chain detects tampering, secrets are redacted before storage (PLAN §12)."""

from __future__ import annotations

from typing import Any

import pytest
from ace_kernel.audit import AuditLog
from ace_kernel.db import Database
from ace_kernel.events import EventBus
from ace_protocol import ChainError


@pytest.fixture
def db() -> Database:
    return Database()


def _append(log: AuditLog, n: int = 3) -> list[dict[str, Any]]:
    return [
        log.append(
            kind="tool.finished",
            domain="apps",
            actor="noah",
            payload={"tool": "app.open", "name": f"YouTube{i}"},
        )
        for i in range(n)
    ]


def test_chain_links_and_verifies(db: Database, clock: Any) -> None:
    log = AuditLog(db, chain="desktop-noah", clock=clock)
    events = _append(log)
    assert [e["index"] for e in events] == [0, 1, 2]
    assert events[0]["prev_hash"] is None and events[2]["prev_hash"] == events[1]["hash"]
    assert log.verify() == 3


def test_edited_event_is_detected(db: Database) -> None:
    log = AuditLog(db, chain="desktop-noah")
    _append(log)
    with db.transaction() as conn:
        conn.execute("UPDATE events SET body = replace(body, 'YouTube1', 'Twitch') WHERE idx = 1")
    with pytest.raises(ChainError):
        log.verify()


def test_deleted_event_is_detected(db: Database) -> None:
    log = AuditLog(db, chain="desktop-noah")
    _append(log)
    with db.transaction() as conn:
        conn.execute("DELETE FROM events WHERE idx = 1")
    with pytest.raises(ChainError):
        log.verify()


def test_secrets_are_redacted_before_hashing_and_storage(db: Database) -> None:
    log = AuditLog(db, chain="desktop-noah")
    event = log.append(
        kind="tool.started",
        domain="mail",
        actor="noah",
        payload={
            "password": "hunter2",
            "nested": {"api_key": "sk-123", "shipping": "DHL", "pin": "1234", "Authorization": "Bearer x"},
            "big": 2**60,
        },
    )
    # everything stored except the random id and the hashes (a hash can contain "1234" by chance)
    random = {"id", "hash", "prev_hash"}
    body = str([{k: v for k, v in e.items() if k not in random} for e in log.events()])
    for secret in ("hunter2", "sk-123", "1234", "Bearer x"):
        assert secret not in body
    assert event["payload_redacted"]["nested"]["shipping"] == "DHL"
    assert event["payload_redacted"]["big"] == str(2**60)
    assert log.verify() == 1


def test_chains_are_independent(db: Database) -> None:
    core, desktop = AuditLog(db, chain="core"), AuditLog(db, chain="desktop-noah")
    _append(core, 2)
    assert _append(desktop, 1)[0]["index"] == 0
    assert core.verify() == 2 and desktop.verify() == 1


def test_bus_receives_events_and_survives_bad_subscribers(db: Database) -> None:
    bus = EventBus()
    seen: list[str] = []
    bus.subscribe("tool.", lambda event: seen.append(event["kind"]))
    bus.subscribe("", lambda event: 1 / 0)
    log = AuditLog(db, chain="desktop-noah", bus=bus)
    _append(log, 1)
    log.append(kind="approval.requested", domain="payment", actor="noah")
    assert seen == ["tool.finished"]
