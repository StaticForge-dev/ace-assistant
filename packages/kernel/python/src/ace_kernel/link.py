"""Sender side of the Desktop ↔ Core link (PLAN §13): a persistent outbox with per-session sequence numbers.

Every outgoing message is stored before it is sent and stays until the peer acknowledges it. On every new
connection (a new session) all unacknowledged messages are sent again with fresh ``seq`` numbers of that
session — the receiver's ``SessionLedger`` drops nothing that is new, and duplicates of *work* are prevented
one level up by idempotency keys (a command that already ran is answered from its stored result).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any
from uuid import uuid4

from ace_protocol import (
    MODELS,
    PROTOCOL_VERSION,
    Envelope,
    EnvelopeAdapter,
    dump_json,
    parse_envelope,
    utc_now,
)
from ace_protocol.wire import MAX_SAFE_INT
from loguru import logger

from .db import Database

#: both ends refuse WebSocket frames over 1 MB (``max_msg_size`` of link_server and link_client)
MAX_FRAME = 1_000_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id             TEXT PRIMARY KEY,
    recipient      TEXT NOT NULL,
    kind           TEXT NOT NULL,
    payload        TEXT NOT NULL,
    correlation_id TEXT,
    created_at     TEXT NOT NULL,
    session_id     TEXT,
    seq            INTEGER
);
CREATE INDEX IF NOT EXISTS idx_outbox_recipient ON outbox(recipient, created_at);
"""


def make_envelope(
    *,
    kind: str,
    payload: dict[str, Any],
    sender: str,
    recipient: str,
    session_id: str,
    seq: int,
    correlation_id: str | None = None,
    ack_required: bool = True,
    envelope_id: str | None = None,
) -> Envelope:
    raw = {
        "v": PROTOCOL_VERSION,
        "id": envelope_id or f"env-{uuid4().hex}",
        "session_id": session_id,
        "seq": seq,
        "ts": utc_now(),
        "correlation_id": correlation_id,
        "sender_device": sender,
        "recipient_device": recipient,
        "kind": kind,
        "payload": payload,
        "ack_required": ack_required,
    }
    return EnvelopeAdapter.validate_python(raw)  # the discriminated union: kind decides the payload model


def close_when_failed(ws: Any, name: str) -> Callable[[asyncio.Task[Any]], None]:
    """Done-callback for a session's sender task: one that ended with an error closes its socket, so the link
    reconnects instead of staying up without sending anything (Codex 26.06)."""

    def done(task: asyncio.Task[Any]) -> None:
        if task.cancelled() or task.exception() is None:
            return
        logger.warning(
            f"{name} abgestürzt ({type(task.exception()).__name__}) — Verbindung wird neu aufgebaut"
        )
        if not ws.closed:
            asyncio.ensure_future(ws.close())

    return done


class Outbox:
    """Durable outgoing messages of one device (``sender``) to its peers."""

    def __init__(self, db: Database, sender: str) -> None:
        self._db = db
        self._sender = sender
        db.script(_SCHEMA)

    def put(
        self, recipient: str, kind: str, payload: dict[str, Any], correlation_id: str | None = None
    ) -> str:
        """Store a message; it is sent on the current or the next connection. Returns its id.
        Raises ``ValueError`` for one that could never go out (bad fields, too big; Codex 33.05)."""
        MODELS[_payload_model(kind)].model_validate(payload)
        item_id = f"out-{uuid4().hex}"
        probe = make_envelope(kind=kind, payload=payload, sender=self._sender, recipient=recipient,
                              session_id="p" * 128, seq=MAX_SAFE_INT, correlation_id=correlation_id,
                              envelope_id=item_id)  # fmt: skip
        _sendable(probe)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO outbox (id, recipient, kind, payload, correlation_id, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    item_id,
                    recipient,
                    kind,
                    json.dumps(payload, ensure_ascii=False),
                    correlation_id,
                    utc_now(),
                ),
            )
        return item_id

    def pending(self, recipient: str) -> int:
        rows = self._db.query("SELECT COUNT(*) AS n FROM outbox WHERE recipient=?", (recipient,))
        return int(rows[0]["n"])

    def next_batch(self, recipient: str, session_id: str, next_seq: int, limit: int = 100) -> list[Envelope]:
        """Envelopes for everything this session has not sent yet, numbered from ``next_seq`` on."""
        envelopes: list[Envelope] = []
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM outbox WHERE recipient=? AND (session_id IS NULL OR session_id != ?)"
                # rowid = insertion order. created_at has only millisecond resolution and the id is random:
                # messages put in the same millisecond used to go out shuffled (found by test_link, M5a).
                " ORDER BY rowid LIMIT ?",
                (recipient, session_id, limit),
            ).fetchall()
            for row in rows:
                seq = next_seq + len(envelopes)
                try:
                    envelope = make_envelope(
                        kind=row["kind"],
                        payload=json.loads(row["payload"]),
                        sender=self._sender,
                        recipient=recipient,
                        session_id=session_id,
                        seq=seq,
                        correlation_id=row["correlation_id"],
                        # the same id on every send: a resend after a lost ack is recognised, never run twice
                        envelope_id=row["id"],  # (Codex 26.01)
                    )
                    _sendable(envelope)
                except ValueError as exc:
                    # an older row that can never go out would block every later one forever (Codex 33.05)
                    logger.error(f"Link: Nachricht {row['id']} ({row['kind']}) unsendbar verworfen: {exc}")
                    conn.execute("DELETE FROM outbox WHERE id=?", (row["id"],))
                    continue
                conn.execute("UPDATE outbox SET session_id=?, seq=? WHERE id=?", (session_id, seq, row["id"]))
                envelopes.append(envelope)
        return envelopes

    def acknowledged(self, recipient: str, session_id: str, acked_seq: int) -> int:
        """The peer confirmed everything up to ``acked_seq`` of this session: forget it. Returns how many."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM outbox WHERE recipient=? AND session_id=? AND seq<=?",
                (recipient, session_id, acked_seq),
            )
            return cursor.rowcount


def _sendable(envelope: Envelope) -> None:
    """Raise ``ValueError`` unless the peer's parser would take exactly this frame (size, numbers, nesting —
    the receiver's own rules, Codex 33.05 + r1 R1.02/R1.03; the probe uses the longest session id)."""
    raw = dump_json(envelope)
    if len(raw.encode("utf-8")) >= MAX_FRAME:  # aiohttp refuses at max_msg_size already (r2 R2.01)
        raise ValueError("Nachricht zu groß für die Core-Verbindung")
    parse_envelope(raw)


_KIND_MODEL = {
    "handshake": "Handshake",
    "ack": "Ack",
    "command": "Command",
    "command_result": "CommandResult",
    "event": "Event",
    "job": "Job",
    "approval_request": "ApprovalRequest",
    "approval_decision": "ApprovalDecision",
    "tool": "Tool",
    "artifact": "Artifact",
    "window": "Window",
    "error": "Error",
}


def _payload_model(kind: str) -> str:
    try:
        return _KIND_MODEL[kind]
    except KeyError:
        raise ValueError(f"unbekannte Nachrichtenart: {kind}") from None
