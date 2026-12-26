"""The order pipeline's state on the core (plan audit 6.29, PLAN §14 "Bestell-Pipeline", after M5d).

The core keeps every service order's stage (briefing → in_arbeit → geliefert) durably and answers for it
when the PC is off (Telegram ``/status``). The work behind each stage — order folder, intake mail, building
the site — needs the Claude subscription and the PC's folders, so it stays on the PC (G2, ADR 0002).

* **The PC is the source:** it writes a stage locally first, then reports every stage the core has not got
  yet (``ShopStore.unsent_stages``) as ``shop.stage`` through its durable outbox — also orders from before
  this feature, and after a crash or a time without a core link. Here it lands in ``core_inbox``.
* **The latest report wins:** one PC's outbox delivers in order and the inbox is applied in order, so a
  report is always that PC's newer state (Noah may also move an order back).
* Only the order id (the core holds it anyway, ``Q_ORDER_SIGNS``) and its stage — no names, amounts or
  items (customer data stays ``sensitive`` on the PC); Telegram gets counts only.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ace_kernel.clock import system_clock, to_wire
from loguru import logger

from .shopify import PIPELINE_STAGES, valid_gid

TOOL = "shop.stage"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS shop_pipeline (
    order_id TEXT PRIMARY KEY, stage TEXT NOT NULL, updated_at TEXT NOT NULL);
"""


def report(order_id: str, stage: str) -> dict[str, Any]:
    """The PC's ``shop.stage`` arguments (one shape for both sides)."""
    return {"order_id": order_id, "stage": stage}


class ShopPipeline:
    def __init__(
        self,
        db: Any,
        devices: Callable[[], list[str]],
        *,
        killswitch: Any,
        clock: Callable[[], datetime] = system_clock,
    ) -> None:
        self._db = db
        self._devices = devices
        self._kill = killswitch
        self._clock = clock
        db.script(_SCHEMA)

    def advance(self, order_id: str, stage: str) -> None:
        """Refuses an unknown stage or order id (ValueError)."""
        if stage not in PIPELINE_STAGES or not valid_gid(order_id, "Order"):
            raise ValueError("Bestell-Stufe ungültig")
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO shop_pipeline (order_id, stage, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(order_id) DO UPDATE SET stage = excluded.stage,"
                " updated_at = excluded.updated_at",
                (order_id, stage, to_wire(self._clock())),
            )

    def handle(self) -> int:
        """The PCs' ``shop.stage`` reports, in order. A broken one is used up with a log line; from the moment
        the Not-Aus holds nothing more is applied (the rest waits)."""
        rows = self._db.query(
            "SELECT device, envelope_id, payload FROM core_inbox WHERE handled_at IS NULL"
            " AND kind = 'command' AND json_extract(payload, '$.tool') = ? ORDER BY rowid",
            (TOOL,),
        )
        devices = set(self._devices())
        done = 0
        for row in rows:
            if self._kill.is_set():
                break
            if row["device"] in devices:  # a revoked PC's late report changes nothing
                try:
                    args = (json.loads(row["payload"]) or {}).get("args") or {}
                    self.advance(str(args["order_id"]), str(args["stage"]))
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    logger.warning(f"Bestell-Stufe vom PC unlesbar — verworfen ({type(exc).__name__})")
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE core_inbox SET handled_at = ? WHERE device = ? AND envelope_id = ?",
                    (to_wire(self._clock()), row["device"], row["envelope_id"]),
                )
            done += 1
        return done

    def stages(self) -> dict[str, str]:
        return {
            r["order_id"]: r["stage"] for r in self._db.query("SELECT order_id, stage FROM shop_pipeline")
        }

    def summary(self) -> str:
        """One line for Telegram — counts only."""
        count = {s: 0 for s in PIPELINE_STAGES}
        for stage in self.stages().values():
            count[stage] += 1
        new, briefing, building = count["erfasst"], count["briefing"], count["in_arbeit"]
        parts = [  # Codex 39.16: a just recorded order is open too
            f"{new} neu erfasst" if new else "",
            f"{briefing} {'wartet' if briefing == 1 else 'warten'} auf Briefing" if briefing else "",
            f"{building} in Arbeit" if building else "",
        ]
        text = ", ".join(p for p in parts if p)
        return f"Aufträge: {text}." if text else "Aufträge: keine offen."
