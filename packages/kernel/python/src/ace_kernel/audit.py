"""Tamper-evident audit log (PLAN §12): hash-chained events with redaction before storage.

- Field names that look secret are masked, and every string value passes ``redact_text`` (known
  secret values + token shapes) — before hashing, so secrets never enter the chain.
- ``verify`` recomputes every hash and link, and compares the last event with a head anchor kept
  outside the event table, so truncating the end of the log is detected too. (Signed checkpoints
  sent to the core follow in M5.)
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from uuid import uuid4

from ace_protocol import MODELS, ChainError, canonical_json, event_hash, verify_chain
from ace_protocol.canonical import MAX_SAFE_INTEGER

from .clock import Clock, system_clock, to_wire
from .db import Database
from .events import EventBus
from .redaction import redact_reference, redact_text

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    chain TEXT    NOT NULL,
    idx   INTEGER NOT NULL,
    id    TEXT    NOT NULL UNIQUE,
    ts    TEXT    NOT NULL,
    kind  TEXT    NOT NULL,
    hash  TEXT    NOT NULL,
    body  TEXT    NOT NULL,
    PRIMARY KEY (chain, idx)
);
"""
_SENSITIVE_KEY = re.compile(
    r"pass(word|wort)?|token|secret|api_?key|authorization|cookie|card_?number|iban|(^|_)(pin|otp|cvc|cvv|2fa)($|_)",
    re.I,
)
_MAX_STRING = 2000
SecretValues = Callable[[], Iterable[str]]


def redact_fields(value: Any, secrets: Iterable[str] = (), *, cut: bool = True) -> Any:
    """JSON-safe copy: secret-looking fields masked, secret values masked everywhere, long strings cut
    (``cut=False``: kept whole — the encrypted evidence must hold the full text, PLAN §12)."""
    secret_list = list(secrets)
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            # a key can carry a secret too (Codex 1.60 r2) — masked like any text; two keys that mask alike
            # stay apart (``#2``), nothing is silently dropped
            name = redact_text(str(k), secret_list)
            name = name[:_MAX_STRING] if cut else name  # the evidence keeps long keys whole (Codex 1.60 r3)
            unique, n = name, 1
            while unique in out:
                n += 1
                unique = f"{name}#{n}"
            out[unique] = "***" if _SENSITIVE_KEY.search(str(k)) else redact_fields(v, secret_list, cut=cut)
        return out
    if isinstance(value, list | tuple):
        return [redact_fields(v, secret_list, cut=cut) for v in value]
    if isinstance(value, str):
        masked = redact_text(value, secret_list)
        return masked[:_MAX_STRING] if cut else masked  # redact first, then cut
    if value is None or isinstance(value, bool):
        return value
    if str(value) in secret_list:  # a PIN or code given as a number (Codex 20.23); exact, so a year stays
        return "***"
    if isinstance(value, float):
        return value
    if isinstance(value, int):
        return value if abs(value) <= MAX_SAFE_INTEGER else str(value)
    return redact_text(str(value), secret_list)[:_MAX_STRING]


def _redact_provenance(entry: dict[str, Any], secrets: list[str]) -> dict[str, Any]:
    """A URL in ``ref`` may carry a known key (Codex M8) — the same redaction as the payload."""
    out = dict(entry)
    if out.get("ref") is not None:
        out["ref"] = redact_reference(str(out["ref"]), secrets)[:2048]
    return out


class AuditLog:
    def __init__(
        self,
        db: Database,
        chain: str,
        clock: Clock = system_clock,
        bus: EventBus | None = None,
        head_path: Path | None = None,
        secret_values: SecretValues | None = None,
    ) -> None:
        self._db = db
        self._chain = chain
        self._clock = clock
        self._bus = bus
        self._head_path = head_path
        self._secret_values = secret_values or (lambda: ())
        self._head: dict[str, Any] | None = self._read_head()
        db.script(_SCHEMA)

    # --- head anchor ----------------------------------------------------------------------

    def _read_head(self) -> dict[str, Any] | None:
        if self._head_path is None or not self._head_path.exists():
            return None
        return json.loads(self._head_path.read_text("utf-8"))

    def _write_head(self, event: dict[str, Any]) -> None:
        self._head = {"chain": self._chain, "index": event["index"], "hash": event["hash"]}
        if self._head_path is not None:
            self._head_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._head_path.with_name(f"{self._head_path.name}.{uuid4().hex}.tmp")  # per writer
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(json.dumps(self._head))
                fh.flush()
                os.fsync(
                    fh.fileno()
                )  # on disk before the rename: a hard crash leaves the old head, not nulls
            os.replace(tmp, self._head_path)

    def redact(self, text: str) -> str:
        return redact_text(text, self._secret_values())

    def redact_reference(self, text: str) -> str:
        return redact_reference(text, self._secret_values())

    def mask_secrets(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The audit's own masking (fields + known secret values + key-like strings), nothing cut — for the
        encrypted evidence (``ace_kernel.evidence``)."""
        return redact_fields(payload, self._secret_values(), cut=False)

    # --- API -----------------------------------------------------------------------------------

    def append(
        self,
        *,
        kind: str,
        domain: str,
        actor: str,
        risk: str = "auto",
        data_class: str = "personal",
        payload: dict[str, Any] | None = None,
        provenance: Iterable[dict[str, Any]] = (),
        correlation_id: str | None = None,
    ) -> dict[str, Any]:
        secrets = list(self._secret_values())
        with self._db.transaction() as conn:
            last = conn.execute(
                "SELECT idx, hash FROM events WHERE chain=? ORDER BY idx DESC LIMIT 1", (self._chain,)
            ).fetchone()
            # the stored anchor must still be in the chain — otherwise the next append would hide a cut-off
            # or deleted log (Codex M8). Read fresh: another writer may have moved it forward.
            head = self._read_head() if self._head_path is not None else self._head
            if head is None and last is not None and self._head_path is not None:
                raise ChainError(
                    "Kopf-Anker des Audit-Logs fehlt — Ace schreibt nichts weiter. "
                    "Siehe docs/runbook.md → Audit."
                )
            if head is not None:
                anchored = conn.execute(
                    "SELECT hash FROM events WHERE chain=? AND idx=?", (self._chain, int(head["index"]))
                ).fetchone()
                if anchored is None or anchored["hash"] != head["hash"]:
                    raise ChainError(
                        "Audit-Log passt nicht mehr zum Kopf-Anker (gekürzt oder verändert) — Ace schreibt "
                        "nichts weiter. Siehe docs/runbook.md → Audit."
                    )
            event: dict[str, Any] = {
                "id": f"evt-{uuid4().hex}",
                "chain": self._chain,
                "index": 0 if last is None else last["idx"] + 1,
                "ts": to_wire(self._clock()),
                "correlation_id": correlation_id,
                "actor": actor,
                "kind": kind,
                "domain": domain,
                "risk": risk,
                "data_class": data_class,
                "provenance": [_redact_provenance(p, secrets) for p in provenance],
                "payload_redacted": redact_fields(payload or {}, secrets),
                "prev_hash": None if last is None else last["hash"],
            }
            event["hash"] = event_hash(event)
            MODELS["Event"].model_validate(event, strict=True)
            conn.execute(
                "INSERT INTO events (chain, idx, id, ts, kind, hash, body) VALUES (?,?,?,?,?,?,?)",
                (
                    self._chain,
                    event["index"],
                    event["id"],
                    event["ts"],
                    kind,
                    event["hash"],
                    canonical_json(event),
                ),
            )
        # Only after COMMIT: a failed transaction must never leave an anchor pointing at a missing event.
        self._write_head(event)
        if self._bus is not None:
            self._bus.publish(event)
        return event

    def events(self, kind_prefix: str = "") -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT body FROM events WHERE chain=? AND kind LIKE ? ORDER BY idx",
            (self._chain, f"{kind_prefix}%"),
        )
        return [json.loads(row["body"]) for row in rows]

    def between(self, start: str, end: str) -> list[dict[str, Any]]:
        """Events of this chain with ``start <= ts < end`` (wire timestamps sort as text), oldest first —
        the HUD weekly review counts from these."""
        rows = self._db.query(
            "SELECT body FROM events WHERE chain=? AND ts >= ? AND ts < ? ORDER BY idx",
            (self._chain, start, end),
        )
        return [json.loads(row["body"]) for row in rows]

    def last_index(self) -> int:
        """Index of the newest event (-1 = empty) — cheap change check for the live activity window."""
        rows = self._db.query("SELECT MAX(idx) AS n FROM events WHERE chain=?", (self._chain,))
        return -1 if rows[0]["n"] is None else int(rows[0]["n"])

    def recent(self, limit: int = 200) -> list[dict[str, Any]]:
        """The newest ``limit`` events of this chain, oldest first (for the HUD audit app)."""
        rows = self._db.query(
            "SELECT body FROM events WHERE chain=? ORDER BY idx DESC LIMIT ?", (self._chain, max(0, limit))
        )
        return [json.loads(row["body"]) for row in reversed(rows)]

    def verify(self) -> int:
        """Raise ``ChainError`` if anything was altered, removed, reordered or cut off; return the count."""
        events = self.events()
        verify_chain(events)
        head = self._read_head() if self._head_path is not None else self._head
        if head is None:
            if events and self._head_path is not None:
                raise ChainError("Kopf-Anker fehlt — Audit-Log unvollständig oder manipuliert")
            return len(events)
        # The anchor is a prefix guarantee: every event up to head.index must exist unchanged. Events after
        # it are allowed (crash between COMMIT and anchor write, or a slower concurrent writer). Deleting
        # log AND anchor together is only caught by the signed checkpoints sent to the core (M5).
        if head["index"] >= len(events) or events[head["index"]]["hash"] != head["hash"]:
            raise ChainError("Ende der Kette fehlt oder weicht vom Kopf-Anker ab")
        return len(events)
