"""Economic-data warnings from the core when the PC is off (M5d, PLAN §14 Makro-Radar „T-60 … Briefing per
Stimme/HUD/Telegram“). Same rule as the briefings (``duties.py``): the PC asks first; the core takes a warning
only when no PC was connected since its warning time (``alert_minutes_before`` before the release), after
``GRACE`` — then by Telegram, with forecast and previous value from the core's own copy of the Forex Factory
calendar (fetched at most hourly, like on the PC). The PC's Makro-Radar extras (scenario, positioning) and the
T+0 announcements stay on the PC.

At most once, as on the PC: a send whose outcome is unclear (an error after it may have gone out) is never
repeated; nothing is sent at or after the release time (old news) — such a warning is written down as missed,
without a notice. Nothing while the Not-Aus holds (checked right before the send; ``by_telegram`` checks it
once more). One warning per release time; events added later to a time that was already warned about are not
sent again by the core.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger

from .duties import Duties
from .macro import ELSEWHERE, Claim, MacroService, spoken_alert

#: the PC gets this long after the warning time before the core even looks
GRACE = timedelta(minutes=3)
TICK_S = 60.0
SERVER_NOTE = "(Vom Server — der PC ist aus.)"


def macro_key(at: datetime) -> str:
    """The job key of a release time — the same on PC and core: ``20261020T1230Z``."""
    return at.astimezone(UTC).strftime("%Y%m%dT%H%MZ")


class ServerMacro:
    def __init__(
        self,
        service: MacroService,
        duties: Duties,
        send: Callable[[str], Awaitable[bool]],
        *,
        clock: Callable[[], datetime],
        killswitch: Any,
    ) -> None:
        self._service = service
        self._duties = duties
        self._send = send
        self._clock = clock
        self._kill = killswitch
        self._stop = asyncio.Event()

    async def tick(self) -> int:
        await asyncio.to_thread(self._duties.handle_pc)
        if self._kill.is_set():
            await asyncio.to_thread(self._service.refresh)
            return 0
        await self._expire()
        claims = await asyncio.to_thread(self._service.due_claims, lambda: not self._kill.is_set())
        sent = 0
        for claim in claims:
            try:
                if await self._one(claim):
                    sent += 1
            except BaseException:
                await asyncio.to_thread(self._service.release, claim)  # given back: the next round decides
                raise
        return sent

    async def _expire(self) -> None:
        """A send that may have gone out (``sending`` left by a crash or cancellation): counted as sent, never
        repeated. The core's warnings whose release time came unsent: missed (never a late one)."""
        for job in await asyncio.to_thread(self._duties.jobs_in, "makro", "sending"):
            await asyncio.to_thread(self._duties.finish, "makro", job, "sent")
            logger.warning(f"Makro-Warnung {job}: Zustellung unklar (abgebrochen) — keine Wiederholung")
        now = self._clock()
        for job in await asyncio.to_thread(self._duties.open_jobs, "makro"):
            try:
                at = datetime.strptime(job, "%Y%m%dT%H%MZ").replace(tzinfo=UTC)
            except ValueError:
                at = None
            if at is None or now >= at:
                await asyncio.to_thread(self._duties.finish, "makro", job, "missed")
                logger.warning(f"Makro-Warnung {job} vom Server nicht gesendet (Termin vorbei)")

    async def _one(self, claim: Claim) -> bool:
        job = macro_key(claim.at)
        warn_at = claim.at - self._service.config.alert_before
        state = await asyncio.to_thread(self._duties.state, "makro", job)
        if state == "sending":  # a send that may have gone out (crash/cancel): never repeated
            await asyncio.to_thread(self._duties.finish, "makro", job, "sent")
            state = "sent"
        if state is not None and state != "taken":
            # the PC's — or the core already warned for this time: done here for good
            await asyncio.to_thread(self._service.finish, claim, ELSEWHERE)
            return False
        if self._clock() < warn_at + GRACE or (
            state is None and not await asyncio.to_thread(self._duties.core_may, "makro", job, warn_at)
        ):
            await asyncio.to_thread(self._service.release, claim)  # the PC's chance (or its job): look again
            return False
        if not await asyncio.to_thread(self._duties.take, "makro", job, warn_at):
            await asyncio.to_thread(self._service.release, claim)
            return False
        events = await asyncio.to_thread(self._service.current, claim)
        now = self._clock()
        if not events:
            await asyncio.to_thread(self._service.finish, claim, "withdrawn")
            await asyncio.to_thread(self._duties.finish, "makro", job, "missed")
            return False
        if now >= claim.at:
            await asyncio.to_thread(self._service.finish, claim, "expired")
            await asyncio.to_thread(self._duties.finish, "makro", job, "missed")
            return False
        if self._kill.is_set():
            await asyncio.to_thread(
                self._service.release, claim
            )  # after the stop is lifted, if still in time
            return False
        text = f"{spoken_alert(events, self._service.config, now=now)}\n\n{SERVER_NOTE}"
        # written down BEFORE Telegram is asked: a crash or cancellation from here on means „may have gone
        # out“ — the next round (``_expire``) counts it as sent and never repeats it (Codex B r1)
        await asyncio.to_thread(self._duties.finish, "makro", job, "sending")
        # checked again right before Telegram (writing the mark took time): never late, never in a Not-Aus
        if self._clock() >= claim.at:
            await asyncio.to_thread(self._duties.finish, "makro", job, "missed")
            await asyncio.to_thread(self._service.finish, claim, "expired")
            return False
        if self._kill.is_set():
            await asyncio.to_thread(self._duties.finish, "makro", job, "taken")
            await asyncio.to_thread(self._service.release, claim)
            return False
        try:
            sent = await self._send(text)
        except Exception as exc:  # noqa: BLE001 — it may have gone out: written down, never repeated
            logger.warning(
                f"Makro-Warnung vom Server: Zustellung unklar ({type(exc).__name__}) — keine Wiederholung"
            )
            await asyncio.to_thread(self._duties.finish, "makro", job, "sent")
            await asyncio.to_thread(self._service.record, claim, "telegram", events, certain=False)
            await asyncio.to_thread(self._service.finish, claim, "delivered")
            return False
        if not sent:  # not paired / stopped right before: surely nothing went out — tried again next round
            await asyncio.to_thread(self._duties.finish, "makro", job, "taken")
            await asyncio.to_thread(self._service.release, claim)
            return False
        # the job first (durable „done“): if the group's own bookkeeping fails after it, nothing is resent
        await asyncio.to_thread(self._duties.finish, "makro", job, "sent")
        await asyncio.to_thread(self._service.record, claim, "telegram", events)
        await asyncio.to_thread(self._service.finish, claim, "delivered")
        logger.info(f"Makro-Warnung {job} vom Server per Telegram (kein PC verbunden)")
        return True

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock
                logger.warning(f"Server-Makro-Warnungen gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_S)

    def stop(self) -> None:
        self._stop.set()
