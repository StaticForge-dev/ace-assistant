"""Credit ledger + budget authority (M6i, PLAN §13b/§15) — lives in the Core, the only authority.

* ``reserve``: once per idempotency key (= one dispatch; a second request for the key is refused, also while
  it is still open — an unclear outcome waits for reconciliation instead of risking a second charge);
  atomically (``BEGIN IMMEDIATE``) books the maximum price of one call against the connector's
  daily budget: ``reserved + settled`` of the day + the new maximum must stay ≤ the budget, otherwise refused.
  Two parallel jobs can never overrun it.
* ``settle``: idempotent. The provider's reported cost is booked; nothing reported → the reserved maximum
  (never less). A reported cost above our ceiling marks the tool for re-pricing (``blocked_tools``).
* ``release``: the call did not happen. An unclear outcome stays ``reserved`` until reconciliation.
* Signatures are Ed25519 with the Core's private key (``key``); the desktop only has the public key.
* ``budget_status``: signed ``ok | spar_modus`` from ``budget.yaml`` (cap, default 30 €) — the desktop only
  accepts it for 10 minutes.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.connectors import (
    ConnectorConfig,
    ConnectorRefused,
    PriceBook,
    monthly_budget,
    sign_reservation,
    sign_status,
)
from ace_kernel.db import Database

BERLIN = ZoneInfo("Europe/Berlin")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS credit_ledger (
    reservation_id TEXT PRIMARY KEY, connector TEXT NOT NULL, tool TEXT NOT NULL, job_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE, max_cost INTEGER NOT NULL, status TEXT NOT NULL,
    settled_cost INTEGER, day TEXT NOT NULL, created_at TEXT NOT NULL, settled_at TEXT,
    price_version TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS credit_blocked (tool TEXT PRIMARY KEY, reason TEXT NOT NULL, at TEXT NOT NULL);
"""


class CreditLedger:
    def __init__(
        self,
        *,
        db: Database,
        connectors: ConnectorConfig,
        prices: PriceBook,
        budget_file: Path,
        key: bytes,
        clock: Clock = system_clock,
    ) -> None:
        self._db = db
        db.script(_SCHEMA)
        self._connectors = connectors
        self._prices = prices
        self._budget_file = budget_file
        self._key = key
        self._clock = clock

    def _day(self, now: datetime) -> str:
        return now.astimezone(BERLIN).date().isoformat()

    def budget_status(self) -> dict[str, Any]:
        budget = monthly_budget(self._budget_file)
        return sign_status(self._key, "spar_modus" if budget.spar else "ok", self._clock())

    def used_today(self, connector: str) -> int:
        rows = self._db.query(
            "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN settled_cost ELSE max_cost END), 0) AS n"
            " FROM credit_ledger WHERE connector=? AND day=? AND status IN ('reserved','settled')",
            (connector, self._day(self._clock())),
        )
        return int(rows[0]["n"])

    def reserve(self, tool: str, max_cost: int, job_id: str, idempotency_key: str) -> dict[str, Any]:
        spec = self._connectors.tool(tool)
        if spec is None or not spec.paid:
            raise ConnectorRefused("Unbekanntes oder kostenloses Werkzeug — keine Reservierung.")
        if spec.op == "purchase":
            raise ConnectorRefused("Käufe macht Ace nie.")
        now = self._clock()
        if monthly_budget(self._budget_file).spar:
            raise ConnectorRefused("Spar-Modus: keine kostenpflichtigen Operationen.")
        if self._prices.price(tool, now.date()) != max_cost:
            raise ConnectorRefused("Preis passt nicht zur Preisliste — verweigert.")
        budget = self._connectors.connectors[spec.connector].daily_budget
        day = self._day(now)  # (the same-key lookup below compares against it)
        with self._db.transaction() as conn:  # BEGIN IMMEDIATE: one reservation at a time
            same = conn.execute(
                "SELECT * FROM credit_ledger WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if conn.execute("SELECT 1 FROM credit_blocked WHERE tool=?", (tool,)).fetchone():
                raise ConnectorRefused("Werkzeug gesperrt: der Anbieter meldete einen höheren Preis.")
            if same is not None:
                # one key = one dispatch: a key is authorized exactly once. A retry after an unclear outcome
                # waits for reconciliation (settle/release) instead of possibly charging twice.
                if (same["tool"], same["max_cost"], same["job_id"]) != (tool, max_cost, job_id):
                    raise ConnectorRefused("Schlüssel schon für einen anderen Aufruf benutzt.")
                if same["status"] == "reserved":
                    raise ConnectorRefused(
                        "Dieser Aufruf läuft schon oder wartet auf den Abgleich — kein zweiter."
                    )
                raise ConnectorRefused("Diese Reservierung ist verbraucht — kein zweiter Aufruf damit.")
            used = conn.execute(
                "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN settled_cost ELSE max_cost END), 0)"
                " FROM credit_ledger WHERE connector=? AND day=? AND status IN ('reserved','settled')",
                (spec.connector, day),
            ).fetchone()[0]
            if used + max_cost > budget:
                raise ConnectorRefused(
                    f"Tagesbudget {spec.connector} erschöpft — das braucht Noahs Freigabe."
                )
            reservation_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO credit_ledger (reservation_id, connector, tool, job_id, idempotency_key, "
                "max_cost,"
                " status, day, created_at, price_version) VALUES (?,?,?,?,?,?, 'reserved', ?,?,?)",
                (reservation_id, spec.connector, tool, job_id, idempotency_key, max_cost, day, to_wire(now),
                 self._prices.version),
            )  # fmt: skip
        return sign_reservation(self._key, reservation_id, tool, max_cost, idempotency_key)

    def settle(self, idempotency_key: str, reported_cost: int | None) -> int:
        """Book the real cost once (repeat = no second booking). Returns the booked cost."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM credit_ledger WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if row is None:
                raise ConnectorRefused("Keine Reservierung zu diesem Schlüssel.")
            if row["status"] == "released":
                raise ConnectorRefused("Reservierung wurde freigegeben — nichts abzurechnen.")
            if reported_cost is not None:
                if isinstance(reported_cost, bool) or not isinstance(reported_cost, int) or reported_cost < 0:
                    raise ConnectorRefused("Gemeldete Kosten unlesbar — bleibt reserviert bis zum Abgleich.")
                if not self._prices.matches(row["tool"], reported_cost):
                    conn.execute(
                        "INSERT OR IGNORE INTO credit_blocked (tool, reason, at) VALUES (?,?,?)",
                        (
                            row["tool"],
                            f"gemeldet {reported_cost} > Obergrenze {row['max_cost']}",
                            to_wire(self._clock()),
                        ),
                    )
            if row["status"] == "settled":
                # a later report may only RAISE the booking (a delayed real cost), never lower it; the same
                # report twice changes nothing
                booked = int(row["settled_cost"])
                if reported_cost is None or reported_cost <= booked:
                    return booked
                cost = reported_cost
            else:
                cost = row["max_cost"] if reported_cost is None else reported_cost
            conn.execute(
                "UPDATE credit_ledger SET status='settled', settled_cost=?, settled_at=?"
                " WHERE reservation_id=?",
                (cost, to_wire(self._clock()), row["reservation_id"]),
            )
            return int(cost)

    def release(self, idempotency_key: str) -> None:
        """The call certainly did not happen (refused before sending)."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE credit_ledger SET status='released', settled_at=?"
                " WHERE idempotency_key=? AND status='reserved'",
                (to_wire(self._clock()), idempotency_key),
            )
