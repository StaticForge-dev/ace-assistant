"""Daily care of the core's artifact store (PLAN §13 quota, plan-audit 1.69).

* **Cleanup** once a day (``ArtifactStore.cleanup``: expired posts, abandoned uploads, failed leftovers).
  The time of the last complete run is kept in ``core.db``: a restart never skips a day; after a crash in the
  middle it runs once more, which is harmless (the cleanup only removes what is due, each in its own lock).
* **A failed cleanup** → a Telegram alert, at most one per day. The alert is kept in ``core.db`` until it went
  out — no bot, a restart or a later successful cleanup never swallow it.
* **Filling up:** one Telegram warning when the store reaches 80 % (``artifacts.WARN_AT``) and one when it
  reaches 90 % (``STOP_AT``: new uploads are refused). Each level is said once; again only after the store was
  seen below it. The watch looks every ten minutes — a rise and fall in between goes unsaid (the store fills
  slowly, by clip uploads).
* **Delivery is at least once:** a warning counts as said only after Telegram took it; if Telegram took it but
  the answer got lost, it comes once more. A fill warning describes the store as it is now: one that could not
  go out is retried while the level still holds — once the store is below it again, there is nothing to warn
  about (a stale „85 % voll“ at 50 % would be wrong). The cleanup alert is kept until it went out.
* **Not-Aus:** nothing is deleted (asked again before every single deletion) and nothing is sent while set.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from ace_kernel.clock import from_wire, to_wire
from ace_kernel.db import Database
from loguru import logger

from .artifacts import STOP_AT, ArtifactStore, Usage

CLEANUP_EVERY = timedelta(days=1)
ALERT_EVERY = timedelta(days=1)
TICK_S = 600.0  # the store changes slowly; ten minutes is soon enough for an 80 % warning

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifact_watch (
    name  TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def level(usage: Usage) -> int:
    """0 = fine, 1 = from 80 % (warning), 2 = from 90 % (no new uploads)."""
    if not usage.accepting:
        return 2
    return 1 if usage.warn else 0


def _gb(size: int) -> str:
    return f"{size / 1024**3:.1f}".replace(".", ",")


def warning_text(usage: Usage) -> str:
    percent = round(usage.ratio * 100)
    filled = f"{_gb(usage.used)} von {_gb(usage.quota)} GB"
    if level(usage) == 2:
        return (
            f"Artefakt-Speicher auf dem Server ist zu {percent} % voll ({filled}). "
            "Neue Clips nimmt er nicht mehr an, bis alte Posts nach 14 Tagen gelöscht sind."
        )
    return (
        f"Artefakt-Speicher auf dem Server ist zu {percent} % voll ({filled}). "
        f"Ab {round(STOP_AT * 100)} % nimmt er keine neuen Clips mehr an."
    )


def failure_text(error: str) -> str:
    return (
        f"Täglicher Aufräum-Job des Artefakt-Speichers auf dem Server ist fehlgeschlagen ({error}). "
        "Sag Claude Bescheid — er schaut ins Server-Log."
    )


class ArtifactWatch:
    def __init__(
        self,
        store: ArtifactStore,
        db: Database,
        send: Callable[[str], Awaitable[bool]],
        *,
        clock: Callable[[], datetime],
        killswitch: Any,
    ) -> None:
        self._store = store
        self._db = db
        self._send = send
        self._clock = clock
        self._kill = killswitch
        self._stop = asyncio.Event()
        db.script(_SCHEMA)

    # --- state in core.db ----------------------------------------------------------------------------

    def _get(self, name: str) -> str | None:
        rows = self._db.query("SELECT value FROM artifact_watch WHERE name=?", (name,))
        return str(rows[0]["value"]) if rows else None

    def _set(self, name: str, value: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO artifact_watch (name, value) VALUES (?, ?)"
                " ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (name, value),
            )

    def _drop(self, name: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM artifact_watch WHERE name=?", (name,))

    def _due(self, name: str, every: timedelta) -> bool:
        last = self._get(name)
        return last is None or from_wire(last) + every <= self._clock()

    def _allowed(self) -> bool:
        return not self._kill.is_set()

    # --- one round -----------------------------------------------------------------------------------

    async def tick(self) -> None:
        """Three parts, each on its own: a broken one never keeps the others from running."""
        for part in (self._cleanup, self._alert, self._fill_level):
            if not self._allowed():
                return
            try:
                await part()
            except Exception:  # noqa: BLE001 — logged with its cause, the next round tries again
                logger.exception(f"Artefakt-Wache: {part.__name__} gestört")

    async def _cleanup(self) -> None:
        if not await asyncio.to_thread(self._due, "cleanup_at", CLEANUP_EVERY) or not self._allowed():
            return
        stopped = False

        def allowed() -> bool:  # remembers a stop, even one lifted again before the run ends (Codex round 2)
            nonlocal stopped
            stopped = stopped or not self._allowed()
            return not stopped

        try:
            removed = await asyncio.to_thread(self._store.cleanup, allowed)
        except Exception as exc:  # noqa: BLE001 — a failed cleanup becomes an alert, never a silent stop
            logger.exception("Artefakt-Speicher: Aufräumen fehlgeschlagen")
            await asyncio.to_thread(self._set, "alert_pending", type(exc).__name__)
            return  # not marked as done: the next round tries again
        if stopped:
            return  # stopped in the middle: not a complete run, the next one after the stop finishes it
        await asyncio.to_thread(self._set, "cleanup_at", to_wire(self._clock()))
        if removed:
            logger.info(f"Artefakt-Speicher aufgeräumt: {len(removed)} entfernt")

    async def _alert(self) -> None:
        error = await asyncio.to_thread(self._get, "alert_pending")
        if error is None or not await asyncio.to_thread(self._due, "alert_at", ALERT_EVERY):
            return
        if not self._allowed():  # right before sending
            return
        if await self._send(failure_text(error)):
            await asyncio.to_thread(self._set, "alert_at", to_wire(self._clock()))
            await asyncio.to_thread(self._drop, "alert_pending")

    async def _fill_level(self) -> None:
        usage = await asyncio.to_thread(self._store.usage)
        now = level(usage)
        said = int(await asyncio.to_thread(self._get, "level_said") or 0)
        if now <= said:
            if now < said:  # seen below: the next rise is said again
                await asyncio.to_thread(self._set, "level_said", str(now))
            return
        if not self._allowed():  # right before sending
            return
        if await self._send(warning_text(usage)):
            await asyncio.to_thread(self._set, "level_said", str(now))

    # --- clock ---------------------------------------------------------------------------------------

    async def run(self) -> None:
        while not self._stop.is_set():
            await self.tick()  # never raises: every part catches and logs its own trouble
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_S)

    def stop(self) -> None:
        self._stop.set()
