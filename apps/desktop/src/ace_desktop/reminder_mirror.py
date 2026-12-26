"""The PC's half of ``ace_core.server_reminders`` (M5d): its pending calendar entries to the core.

Every ``TICK_S`` the still-pending entries (reminders, timers, events with a reminder — not announced, not
cancelled) are compared with what was last handed to the link; when they changed — and once after every
start — the whole list (with every cancellation not handed over yet, at most 500 per message: the core must
not send those either, even one it already took) goes into the durable link outbox (``calendar.mirror``,
stamped ``as_of``). The outbox delivers it on the current or the next connection; the core keeps the newest.
While the Not-Aus holds nothing is sent (like the brain snapshot). Without a link nothing runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from ace_core.server_reminders import MAX_ENTRIES, TOOL, mirror_args
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from loguru import logger

CORE = "core"
TICK_S = 15.0
#: cancellations handed to the outbox — each goes to the core exactly once, however long ago it was
#: plus the list's order: one series per database, a revision counted up before every list (never the clock)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS reminder_mirror_cancels (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS reminder_mirror_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class ReminderMirror:
    def __init__(self, calendar: Calendar, link: Any, *, killswitch: Any, db: Database) -> None:
        self._calendar = calendar
        self._link = link  # core_link.LinkClient (its durable ``outbox``)
        self._kill = killswitch
        self._db = db  # the PC's database: which cancellations are already in the outbox
        self._sent: str | None = None  # this run: the fingerprint of the last list handed to the outbox
        self._warned = False
        self._stop = asyncio.Event()
        db.script(_SCHEMA)
        with db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO reminder_mirror_meta (key, value) VALUES ('series', ?)",
                (uuid.uuid4().hex,),
            )
            conn.execute("INSERT OR IGNORE INTO reminder_mirror_meta (key, value) VALUES ('rev', '0')")
        self._series = db.query("SELECT value FROM reminder_mirror_meta WHERE key = 'series'")[0]["value"]

    def _next_rev(self) -> int | None:
        """Counted up and stored BEFORE the list is queued: a crash in between only leaves a gap (a reused
        number would make the core drop the list as „seen“). None: a Not-Aus holds, nothing counted."""
        with self._db.transaction() as conn:
            if self._kill.is_set():
                return None
            conn.execute(
                "UPDATE reminder_mirror_meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'rev'"
            )
            return int(
                conn.execute("SELECT value FROM reminder_mirror_meta WHERE key = 'rev'").fetchone()["value"]
            )

    def _warn_if_too_many(self) -> None:
        """A calendar from before the 500 limit may hold more: the soonest 500 go — said in the log, never
        silently (each one announced makes room for the next)."""
        n = self._db.query(
            "SELECT COUNT(*) AS n FROM calendar WHERE remind_at IS NOT NULL AND announced_at IS NULL"
            " AND cancelled_at IS NULL"
        )[0]["n"]
        if n > MAX_ENTRIES and not self._warned:
            logger.warning(
                f"Erinnerungen: {n} offen — nur die nächsten {MAX_ENTRIES} liegen auch auf dem Server"
            )
        self._warned = n > MAX_ENTRIES

    def _unsent_cancellations(self) -> list[str]:
        rows = self._db.query(
            "SELECT id FROM calendar WHERE cancelled_at IS NOT NULL"
            " AND id NOT IN (SELECT id FROM reminder_mirror_cancels) ORDER BY cancelled_at, id LIMIT ?",
            (MAX_ENTRIES,),
        )
        return [r["id"] for r in rows]

    def sync(self) -> bool:
        """Hand the list to the outbox if it changed or a cancellation is still unsent. True: one went out."""
        if self._kill.is_set():
            return False
        cancelled = self._unsent_cancellations()
        entries = self._calendar.pending(MAX_ENTRIES)
        listed = mirror_args(entries, datetime.now(UTC), cancelled)["entries"]
        fingerprint = hashlib.sha256(json.dumps(listed, sort_keys=True).encode()).hexdigest()
        if fingerprint == self._sent and not cancelled:
            return False
        self._warn_if_too_many()
        if self._kill.is_set():  # right before it is queued: a stop that came while the list was built
            return False
        rev = self._next_rev()
        if rev is None or self._kill.is_set():  # right before it is queued (counting took a transaction)
            return False
        args = mirror_args(entries, datetime.now(UTC), cancelled, series=self._series, rev=rev)
        command_id = f"pc-{uuid.uuid4().hex}"
        self._link.outbox.put(CORE, "command", {
            "id": command_id, "tool": TOOL, "args": args, "target": "core", "job_id": None,
            "idempotency_key": command_id,
            "provenance": [{"source": "system", "ref": "pc", "ts": args["as_of"]}],
        })  # fmt: skip
        # only now: the outbox holds them durably until the core has them (a crash in between: sent again)
        with self._db.transaction() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO reminder_mirror_cancels (id) VALUES (?)", [(i,) for i in cancelled]
            )
        self._sent = fingerprint
        return True

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.sync)
            except Exception as exc:  # noqa: BLE001 — next round; the PC still announces its own
                logger.warning(f"Erinnerungen nicht zum Server gespiegelt ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_S)

    def stop(self) -> None:
        self._stop.set()
