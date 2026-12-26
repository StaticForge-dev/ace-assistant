"""The PC's half of ``ace_core.server_paper``: its open and waiting paper
trades to the core, so the core can watch stops, targets and time stops while the PC is off.

Every ``TICK_S`` the open/pending trades of every paper account (the scanner desk in Ace's database, the arena
in ``arena.db``) are compared with what was last handed to the link; when they changed — and once after every
start — the whole list goes into the durable link outbox (``paper.mirror``, numbers and fixed words only,
never the arena's note). The core keeps the newest. While the Not-Aus holds nothing is sent. Without a link
nothing runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any

from ace_core.server_paper import FIELDS, MAX_TRADES, TOOL, mirror_args
from ace_kernel.db import Database
from loguru import logger

CORE = "core"
TICK_S = 30.0
#: the core walks candles from the mirrored last look: a fresh one now and then keeps that walk short
REFRESH_S = 900.0
_SCHEMA = "CREATE TABLE IF NOT EXISTS paper_mirror_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"


def open_rows(dbs: list[Database]) -> list[dict[str, Any]]:
    """Every account's open and waiting trades, oldest first (an account without a paper table: none)."""
    rows: list[dict[str, Any]] = []
    for db in dbs:
        if not db.query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_trades'"):
            continue
        rows.extend(
            {name: r[name] for name in FIELDS}
            for r in db.query(
                "SELECT * FROM paper_trades WHERE state IN ('open','pending') ORDER BY opened_at"
            )
        )
    rows.sort(key=lambda r: (r["opened_at"], r["id"]))
    return rows[:MAX_TRADES]


class PaperMirror:
    def __init__(self, accounts: list[Database], link: Any, *, killswitch: Any, db: Database) -> None:
        self._accounts = accounts
        self._link = link  # core_link.LinkClient (its durable ``outbox``)
        self._kill = killswitch
        self._db = db  # the PC's database: series + revision of the lists
        self._sent: str | None = None  # this run: the fingerprint of the last list handed to the outbox
        self._sent_at = 0.0  # monotonic
        self._stop = asyncio.Event()
        db.script(_SCHEMA)
        with db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO paper_mirror_meta (key, value) VALUES ('series', ?)",
                (uuid.uuid4().hex,),
            )
            conn.execute("INSERT OR IGNORE INTO paper_mirror_meta (key, value) VALUES ('rev', '0')")
        self._series = db.query("SELECT value FROM paper_mirror_meta WHERE key = 'series'")[0]["value"]

    def _next_rev(self) -> int | None:
        """Counted up and stored BEFORE the list is queued (a reused number would make the core drop it)."""
        with self._db.transaction() as conn:
            if self._kill.is_set():
                return None
            conn.execute("UPDATE paper_mirror_meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'rev'")
            return int(
                conn.execute("SELECT value FROM paper_mirror_meta WHERE key = 'rev'").fetchone()["value"]
            )

    def sync(self) -> bool:
        """Hand the list to the outbox if it changed. True: one went out."""
        if self._kill.is_set():
            return False
        rows = open_rows(self._accounts)
        # the last look moves every minute: not a change by itself (``REFRESH_S`` sends it now and then)
        shape = [{k: v for k, v in r.items() if k != "checked_until"} for r in rows]
        fingerprint = hashlib.sha256(json.dumps(shape, sort_keys=True).encode()).hexdigest()
        if fingerprint == self._sent and time.monotonic() - self._sent_at < REFRESH_S:
            return False
        rev = self._next_rev()
        if rev is None or self._kill.is_set():
            return False
        args = mirror_args(rows, datetime.now(UTC), series=self._series, rev=rev)
        command_id = f"pc-{uuid.uuid4().hex}"
        self._link.outbox.put(CORE, "command", {
            "id": command_id, "tool": TOOL, "args": args, "target": "core", "job_id": None,
            "idempotency_key": command_id,
            "provenance": [{"source": "system", "ref": "pc", "ts": args["as_of"]}],
        })  # fmt: skip
        self._sent, self._sent_at = fingerprint, time.monotonic()
        return True

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.sync)
            except Exception as exc:  # noqa: BLE001 — next round; the PC still watches its own
                logger.warning(f"Paper-Trades nicht zum Server gespiegelt ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_S)

    def stop(self) -> None:
        self._stop.set()
