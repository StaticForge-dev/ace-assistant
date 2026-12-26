"""Receiver side of the envelope sequence contract (protocol Envelope/Ack, PLAN §13).

Per (sender, session) the receiver persists a high-water mark: the highest seq it has accepted
without gaps. Duplicates at or below it are dropped, gaps are not accepted (the sender resends),
and acknowledgements are cumulative. ``accept`` is the ingress gate: the M5 transport must pass
every inbound envelope through it before anything is dispatched.
"""

from __future__ import annotations

from typing import Any

from ace_protocol import MODELS, Envelope, parse_envelope

from .db import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    sender     TEXT NOT NULL,
    session_id TEXT NOT NULL,
    high_water INTEGER NOT NULL,
    PRIMARY KEY (sender, session_id)
);
"""


class SessionLedger:
    ACCEPTED, DUPLICATE, GAP, MISROUTED = "accepted", "duplicate", "gap", "misrouted"

    def __init__(self, db: Database) -> None:
        self._db = db
        db.script(_SCHEMA)

    def receive(self, sender: str, session_id: str, seq: int) -> str:
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT high_water FROM sessions WHERE sender=? AND session_id=?", (sender, session_id)
            ).fetchone()
            high_water = -1 if row is None else int(row["high_water"])
            if seq <= high_water:
                return self.DUPLICATE
            if seq != high_water + 1:
                return self.GAP
            conn.execute(
                "INSERT INTO sessions (sender, session_id, high_water) VALUES (?,?,?)"
                " ON CONFLICT(sender, session_id) DO UPDATE SET high_water=excluded.high_water",
                (sender, session_id, seq),
            )
        return self.ACCEPTED

    def check(self, sender: str, session_id: str, seq: int) -> str:
        """Like ``receive`` but without moving the high-water mark. The transport calls ``commit`` only
        after the envelope was durably handled — advancing first meant a failed dispatch was later taken
        for a duplicate and acknowledged without ever running (Codex review 2026-09-24)."""
        rows = self._db.query(
            "SELECT high_water FROM sessions WHERE sender=? AND session_id=?", (sender, session_id)
        )
        high_water = -1 if not rows else int(rows[0]["high_water"])
        if seq <= high_water:
            return self.DUPLICATE
        return self.ACCEPTED if seq == high_water + 1 else self.GAP

    def commit(self, sender: str, session_id: str, seq: int) -> bool:
        """Move the high-water mark to ``seq`` — only as the next one (never skips, never goes back)."""
        return self.receive(sender, session_id, seq) == self.ACCEPTED

    def accept(self, raw: str | bytes, *, recipient: str) -> tuple[str, Envelope | None]:
        """Ingress gate. Invalid envelopes raise ``ValueError``; only ``accepted`` returns the envelope
        for dispatch — duplicates, gaps and envelopes addressed to someone else never reach a handler."""
        envelope = parse_envelope(raw)
        if envelope.recipient_device != recipient:
            return self.MISROUTED, None
        status = self.receive(envelope.sender_device, envelope.session_id, envelope.seq)
        return status, envelope if status == self.ACCEPTED else None

    def ack(self, sender: str, session_id: str) -> dict[str, Any] | None:
        """Cumulative Ack payload for everything accepted so far, or None if nothing arrived yet."""
        rows = self._db.query(
            "SELECT high_water FROM sessions WHERE sender=? AND session_id=?", (sender, session_id)
        )
        if not rows:
            return None
        ack = {"session_id": session_id, "acked_seq": int(rows[0]["high_water"])}
        MODELS["Ack"].model_validate(ack, strict=True)
        return ack
