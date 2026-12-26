"""Approvals bound to exactly one action (PLAN §12).

A request binds tool + canonical args hash + target + nonce and expires after 5 minutes. A
decision must echo the nonce and come from Noah. ``consume`` runs directly before execution and
passes only for an approved, unexpired, unused approval of exactly this call — then marks it used.

The stored row never holds the argument VALUES (Codex 1.60 r7: ``kernel.db`` is kept for good and is in
the PC's backups — a sensitive reply text in ``args_preview`` would outlive the evidence's 90 days): only
their hash — keyed (``bind``, from the evidence key) wherever the kernel has that key, so guessable
arguments cannot be confirmed from the file either (Codex 1.60 r8). The preview (secrets masked) lives in the
returned request (HUD card, Telegram) and nowhere on disk; when the store opens, older rows lose their
preview and stored hash, and every expired row its ``args_hash`` (it can never be used again).
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from uuid import uuid4

from ace_protocol import MODELS, args_hash, canonical_json

from .clock import Clock, from_wire, system_clock, to_wire
from .db import Database

_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    id          TEXT PRIMARY KEY,
    tool        TEXT NOT NULL,
    target      TEXT NOT NULL,
    args_hash   TEXT NOT NULL,
    nonce       TEXT NOT NULL,
    request     TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    decision    TEXT,
    decided_by  TEXT,
    decided_at  TEXT,
    channel     TEXT,
    consumed_at TEXT
);
"""


class ApprovalError(ValueError):
    pass


class ApprovalStore:
    def __init__(self, db: Database, clock: Clock = system_clock, ttl_seconds: int = 300) -> None:
        self._db = db
        self._clock = clock
        self._ttl = timedelta(seconds=ttl_seconds)
        #: keyed form of the argument hash for the stored row (``EvidenceStore.binding``); None = plain hash
        #: (no evidence key: sensitive calls are refused before they ever ask)
        self.bind: Callable[[str], str] | None = None
        db.script(_SCHEMA)
        self._scrub()

    def _stored(self, digest: str) -> str:
        return self.bind(digest) if self.bind is not None else digest

    def _scrub(self) -> None:
        """Older rows kept ``args_preview`` and the plain hash — they lose both and their ``args_hash``, even
        when not yet expired (that hash is unkeyed; Noah approves again — Codex 1.60 r9); expired rows keep
        no hash at all (overwritten pages zeroed: ``secure_delete``)."""
        now = self._clock()
        changes: list[tuple[str, str, str]] = []
        for row in self._db.query("SELECT id, request, args_hash, expires_at FROM approvals"):
            request, digest = row["request"], row["args_hash"]
            if '"args_preview"' in request or '"canonical_args_hash"' in request:
                digest = ""  # a legacy row: its hash was never keyed
                try:
                    stored = json.loads(request)
                    stored.pop("args_preview", None)
                    stored.pop("canonical_args_hash", None)
                    request = canonical_json(stored)
                except Exception:  # noqa: BLE001 — unreadable: keep nothing of it
                    request = "{}"
            try:
                expired = from_wire(row["expires_at"]) <= now
            except Exception:  # noqa: BLE001
                expired = True
            if expired:
                digest = ""
            if (request, digest) != (row["request"], row["args_hash"]):
                changes.append((request, digest, row["id"]))
        if changes:
            self._db.script("PRAGMA secure_delete=ON;")
            with self._db.transaction() as conn:
                conn.executemany("UPDATE approvals SET request=?, args_hash=? WHERE id=?", changes)

    def request(
        self,
        *,
        tool: str,
        target: str,
        args: dict[str, Any],
        actor: str,
        risk_text: str,
        preview_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """``preview_args``: what Noah is shown (the executor masks secrets); bound is always ``args``."""
        now = self._clock()
        preview = canonical_json(args if preview_args is None else preview_args)
        if len(canonical_json(args)) > 2000 or len(preview) > 2000:
            raise ApprovalError("Argumente zu umfangreich für eine lesbare Freigabe — bitte aufteilen")
        request = {
            "id": f"apr-{uuid4().hex[:16]}",
            "tool": tool,
            "canonical_args_hash": args_hash(tool, target, args),
            "args_preview": preview,
            "risk_text": risk_text[:500] or "Freigabe nötig",
            "target": target,
            "actor": actor,
            "nonce": secrets.token_hex(16),
            "expires_at": to_wire(now + self._ttl),
        }
        MODELS["ApprovalRequest"].model_validate(request, strict=True)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO approvals (id, tool, target, args_hash, nonce, request, expires_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    request["id"],
                    tool,
                    target,
                    self._stored(request["canonical_args_hash"]),
                    request["nonce"],
                    canonical_json(
                        {k: v for k, v in request.items() if k not in ("args_preview", "canonical_args_hash")}
                    ),
                    request["expires_at"],
                ),
            )
        return request

    def decide(
        self, *, approval_id: str, decision: str, decided_by: str, nonce: str, channel: str
    ) -> dict[str, Any]:
        now = self._clock()
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if row is None:
                raise ApprovalError("Freigabe unbekannt")
            if row["decision"] is not None:
                raise ApprovalError("Freigabe wurde bereits entschieden")
            if not secrets.compare_digest(row["nonce"], nonce):
                raise ApprovalError("Nonce passt nicht zur Freigabe")
            if now >= from_wire(row["expires_at"]):
                raise ApprovalError("Freigabe ist abgelaufen")
            if decided_by != "noah":
                raise ApprovalError("Nur Noah kann freigeben")
            answer = {
                "approval_id": approval_id,
                "decision": decision,
                "decided_by": decided_by,
                "decided_at": to_wire(now),
                "nonce": nonce,
                "channel": channel,
            }
            MODELS["ApprovalDecision"].model_validate(answer, strict=True)
            conn.execute(
                "UPDATE approvals SET decision=?, decided_by=?, decided_at=?, channel=? WHERE id=?",
                (decision, decided_by, answer["decided_at"], channel, approval_id),
            )
        return answer

    def consume(self, *, approval_id: str, tool: str, target: str, args: dict[str, Any]) -> None:
        now = self._clock()
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if row is None:
                raise ApprovalError("Freigabe unbekannt")
            if row["decision"] != "approved":
                raise ApprovalError("Freigabe liegt nicht vor")
            if row["consumed_at"] is not None:
                raise ApprovalError("Freigabe wurde schon verwendet")
            if now >= from_wire(row["expires_at"]):
                raise ApprovalError("Freigabe ist abgelaufen")
            if row["tool"] != tool or row["target"] != target:
                raise ApprovalError("Freigabe gilt für eine andere Aktion")
            if not row["args_hash"] or not secrets.compare_digest(
                row["args_hash"], self._stored(args_hash(tool, target, args))
            ):
                raise ApprovalError("Argumente wurden nach der Freigabe geändert")
            conn.execute("UPDATE approvals SET consumed_at=? WHERE id=?", (to_wire(now), approval_id))
