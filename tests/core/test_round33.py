"""Codex round 33 (protocol + Desktop<->Core link, PLAN §6/§13): the fixes in one place
(``docs/plan-audit-gaps-33.md``)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import aiohttp
import pytest
from ace_core.link_server import CLOSE_PROTOCOL
from ace_kernel.db import Database
from ace_kernel.link import MAX_FRAME, Outbox
from ace_protocol import ChainError, dump_json, event_hash, parse_envelope, verify_chain
from ace_protocol.wire import MAX_SAFE_INT

from .test_link_server import PC, Core, _closed_with, _hello, _next, running
from .test_link_server import run as run_async


def _error_envelope(payload_code: object) -> str:
    return json.dumps({
        "v": "1.0.0", "id": "env-1", "session_id": "s", "seq": 1, "ts": "2026-12-03T10:00:00.000Z",
        "correlation_id": None, "sender_device": "pc", "recipient_device": "core", "kind": "error",
        "payload": {"code": "X", "message_de": "x", "retryable": False, "details": {"n": payload_code}},
        "ack_required": True,
    })  # fmt: skip


def test_33_08_unsafe_integers_and_infinity_are_refused() -> None:
    raw = _error_envelope(1)
    assert parse_envelope(raw.replace('"n": 1', f'"n": {MAX_SAFE_INT}'))
    with pytest.raises(ValueError):
        parse_envelope(raw.replace('"n": 1', f'"n": {MAX_SAFE_INT + 2}'))
    with pytest.raises(ValueError):
        parse_envelope(raw.replace('"n": 1', '"n": 1e400'))


def test_33_08_nan_is_never_dumped() -> None:
    envelope = parse_envelope(_error_envelope(1))
    bad = envelope.model_copy(
        update={"payload": envelope.payload.model_copy(update={"details": {"n": math.nan}})}
    )
    assert parse_envelope(dump_json(bad))  # never „NaN“ on the wire: the peer can always read it


def test_33_06_deep_nesting_is_a_protocol_error_not_a_crash() -> None:
    with pytest.raises(ValueError):
        parse_envelope(_error_envelope(1).replace('"n": 1', '"n": ' + "[" * 100_000 + "]" * 100_000))


def test_33_05_an_unsendable_message_is_refused_and_an_old_one_never_blocks(tmp_path: Path) -> None:
    outbox = Outbox(Database(tmp_path / "db.sqlite"), "core")
    big = {"code": "X", "message_de": "x" * MAX_FRAME, "retryable": False, "details": {}}
    with pytest.raises(ValueError):
        outbox.put(PC, "error", big)
    ok = outbox.put(PC, "error", {"code": "Y", "message_de": "y", "retryable": False, "details": {}})
    # a row stored before this check (older code) — it must not stop the ones behind it
    with outbox._db.transaction() as conn:  # noqa: SLF001
        conn.execute("UPDATE outbox SET payload=? WHERE id=?", (json.dumps(big), ok))
    outbox.put(PC, "error", {"code": "Z", "message_de": "z", "retryable": False, "details": {}})
    batch = outbox.next_batch(PC, "sess-1", 0)
    assert [e.payload.code for e in batch] == ["Z"]  # type: ignore[union-attr]
    assert [e.seq for e in batch] == [0]  # no hole where the dropped one was
    assert outbox.pending(PC) == 1


def _event(index: int, prev: str | None, chain: str = "audit") -> dict[str, object]:
    event: dict[str, object] = {
        "id": f"evt-{index}", "ts": "2026-12-03T10:00:00.000Z", "correlation_id": None, "actor": "system",
        "kind": "x", "domain": "d", "risk": "low", "data_class": "internal", "provenance": [],
        "payload_redacted": {}, "chain": chain, "index": index, "prev_hash": prev,
    }  # fmt: skip
    event["hash"] = event_hash(event)
    return event


def test_33_07_a_new_genesis_after_a_trusted_anchor_is_a_reset() -> None:
    verify_chain([_event(0, None)])
    with pytest.raises(ChainError):
        verify_chain([_event(0, None)], "a" * 64)


def test_33_12_a_foreign_protocol_major_is_refused() -> None:
    core = Core()

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            hello = json.loads(_hello(core.token, "sess-1"))
            hello["payload"]["protocol_version"] = "2.0.0"
            await ws.send_str(json.dumps(hello))
            assert await _closed_with(ws) == CLOSE_PROTOCOL

    run_async(scenario)


# --- Codex r1 on the fixes ----------------------------------------------------------------------------


def test_r1_01_a_handshake_continuing_an_old_session_is_refused() -> None:
    core = Core()

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-1"))
            await _next(ws, "ack")
            await ws.close()
            ws = await http.ws_connect(url)
            hello = json.loads(_hello(core.token, "sess-1"))
            hello["seq"] = 1  # the next number the old session expects
            await ws.send_str(json.dumps(hello))
            assert await _closed_with(ws) == CLOSE_PROTOCOL

    run_async(scenario)


def test_r1_02_a_number_the_peer_would_refuse_never_enters_the_outbox(tmp_path: Path) -> None:
    outbox = Outbox(Database(tmp_path / "db.sqlite"), "core")
    payload = {"code": "X", "message_de": "x", "retryable": False, "details": {"n": MAX_SAFE_INT + 2}}
    with pytest.raises(ValueError):
        outbox.put(PC, "error", payload)
    assert outbox.pending(PC) == 0
