"""Briefings from the core when the PC is off (M5d, PLAN §14: Briefings 10:00 + 18:30 — HUD if the PC is
on, otherwise Telegram). Who delivers is decided in ``duties.py`` (the core decides, the PC asks first): the
core takes a slot only when no PC was connected since its time, after ``GRACE`` — then it sends by Telegram,
from what the core itself knows: its calendar (reminders set on Telegram), the news, the week plan, and the
entries Noah set on the PC by voice as the PC last mirrored them (``server_reminders``, named with that
time) — without a mirror the briefing says it cannot see them. Once per day and slot (``BriefingLog`` in
the core's own database), never after the catch-up window, nothing while the Not-Aus holds (checked right
before every send; ``by_telegram`` checks it once more right before Telegram). A slot that is the core's —
taken, or never taken although no PC was there — and did not go out within its window gets a short notice.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

from ace_kernel.calendar import Calendar
from loguru import logger

from .briefing import Briefing, BriefingLog, ScheduleConfig, Slot, compose, focus_line
from .duties import Duties

#: the PC gets this long after the slot's time before the core even looks (a PC starting up connects first)
GRACE = timedelta(minutes=5)
#: later than this after the slot's time, the core says „verspätet“
LATE = timedelta(minutes=10)
TICK_S = 30.0
MAX_TEXT = 4000
SERVER_NOTE = (
    "(Vom Server — der PC ist aus. Was du am PC per Stimme eingetragen hast, sehe ich erst, wenn er an ist.)"
)
#: the PC mirrored its pending entries (``server_reminders``): they are in, with the time of that list
SERVER_NOTE_MIRROR = "(Vom Server — der PC ist aus. Deine Einträge vom PC: Stand {when}.)"
MISSED = "Nicht zugestellt (bis zum Ende der Frist ging es nicht — Telegram oder Server): {labels}."
#: a notice names at most this many briefings (after a long outage: „… und 40 weitere“)
MAX_LISTED = 10


def key(slot: Slot, day: str) -> str:
    return f"{slot.name}:{day}"


def _fit(body: str, note: str) -> str:
    """Body shortened (visibly) so the server note (who sent it, mirror age) always fits (25.08)."""
    room = MAX_TEXT - len(note) - 2
    if len(body) > room:
        cut = "\n… (gekürzt, Rest im Ace-OS)"
        body = body[: max(0, room - len(cut))].rstrip() + cut
    return f"{body}\n\n{note}"


class ServerBriefings:
    def __init__(
        self,
        schedule: ScheduleConfig,
        log: BriefingLog,
        duties: Duties,
        calendar: Calendar,
        send: Callable[[str], Awaitable[bool]],
        *,
        clock: Callable[[], datetime],
        killswitch: Any,
        news: Any = None,
        mirror: Any = None,
    ) -> None:
        self._schedule = schedule
        self._mirror = mirror  # server_reminders.PcReminders — the PC's voice entries, as last mirrored
        self._log = log
        self._duties = duties
        self._calendar = calendar
        self._send = send
        self._clock = clock
        self._kill = killswitch
        self._news = news  # ace_core.news.NewsService, or None (no feeds configured)
        self._stop = asyncio.Event()

    def build(self, slot: Slot, *, late: bool) -> Briefing:
        """The core's briefing — real data only (``compose`` names every gap)."""
        now = self._clock()
        tz = self._schedule.tz
        local = now.astimezone(tz)
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        digest = None
        if self._news is not None:
            self._news.refresh()  # never raises: a dead feed is named in the briefing
            digest = self._news.digest(count=3)

        def entries(start: datetime, end: datetime) -> list[Any]:
            own = self._calendar.between(start, end)
            theirs = self._mirror.between(start, end) if self._mirror is not None else []
            return sorted([*own, *theirs], key=lambda e: e.starts_at)

        return compose(
            slot=slot,
            now=now,
            today=entries(midnight, midnight + timedelta(days=1)),
            tomorrow=entries(midnight + timedelta(days=1), midnight + timedelta(days=2)),
            digest=digest,
            late=late,
            tz=tz,
            focus=focus_line(self._schedule, now),
        )

    def _slots(self, now: datetime) -> list[tuple[Slot, datetime]]:
        """The slots whose time has come and that are not settled yet — everything after ``checked_until``
        (at first: the system's first start), however long the core or Telegram was away — plus every slot
        still within its window, also one from before the first start (Codex r7: a core first started at 10:01
        still delivers the 10:00 briefing). Sorted, each once."""
        local = now.astimezone(self._schedule.tz)
        since = self._duties.checked_until("briefing")
        found: set[tuple[datetime, str]] = set()
        first = min(since.astimezone(self._schedule.tz).date(), (local - self._schedule.catch_up).date())
        day = first
        while day <= local.date():
            for slot in self._schedule.slots:
                scheduled = datetime.combine(day, slot.at, self._schedule.tz)
                if scheduled > local:
                    continue
                settled = scheduled < since or (scheduled == since and since != self._duties.started)
                if not settled or local <= scheduled + self._schedule.catch_up:
                    found.add((scheduled, slot.name))
            day += timedelta(days=1)
        slots = {s.name: s for s in self._schedule.slots}
        return [(slots[name], scheduled) for scheduled, name in sorted(found)]

    async def tick(self) -> int:
        await asyncio.to_thread(self._duties.handle_pc)
        if self._kill.is_set():
            return 0  # after the stop is lifted, still within the window, it comes
        delivered = 0
        now = self._clock()
        over: list[tuple[Slot, datetime]] = []
        for slot, scheduled in self._slots(now):
            if now > scheduled + self._schedule.catch_up:
                over.append((slot, scheduled))
            elif now >= scheduled + GRACE and await self._one(slot, scheduled):
                delivered += 1
        await self._missed(over)
        if over:  # every slot over its window is settled now: the PC's, over, or a tracked ``taken`` job
            await asyncio.to_thread(self._duties.check, "briefing", max(scheduled for _, scheduled in over))
        return delivered

    def _when(self, job: str) -> tuple[Slot | None, datetime | None]:
        """``morgen:2026-10-20`` → its slot and moment (None for a slot no longer in the schedule)."""
        name, _, day = job.partition(":")
        slot = next((s for s in self._schedule.slots if s.name == name), None)
        try:
            return slot, (
                datetime.combine(date.fromisoformat(day), slot.at, self._schedule.tz) if slot else None
            )
        except ValueError:
            return slot, None

    async def _missed(self, over: list[tuple[Slot, datetime]]) -> None:
        """Slots whose window is over and that were the core's — taken but unsent, or never taken although no
        PC was there (building failed, Telegram or the core down, a long Not-Aus) — and every other job the
        core took and never finished: Noah hears it in ONE message, retried each round until it went out. A
        never-taken slot is reserved first (``take``: under the lock, the PCs' questions and reports first,
        presence checked) — a PC's slot stays the PC's."""
        for slot, scheduled in over:
            job = key(slot, scheduled.date().isoformat())
            if await asyncio.to_thread(self._duties.state, "briefing", job) is None:
                await asyncio.to_thread(self._duties.take, "briefing", job, scheduled)  # fails: a PC's job
        now = self._clock()
        due: list[tuple[datetime, str, str]] = []  # (moment, job, label) — over and still taken
        for job in await asyncio.to_thread(self._duties.open_jobs, "briefing"):
            slot, scheduled = self._when(job)
            if slot is not None and scheduled is not None:
                if now <= scheduled + self._schedule.catch_up:
                    continue  # still within its window: ``_one`` keeps trying
                due.append((scheduled, job, f"{slot.label} vom {scheduled:%d.%m. %H:%M} Uhr"))
            else:
                due.append((datetime.min.replace(tzinfo=self._schedule.tz), job, f"Briefing {job}"))
        if not due or self._kill.is_set():
            return
        names = [label for _, _, label in sorted(due)]
        more = len(names) - MAX_LISTED
        text = ", ".join(names[:MAX_LISTED]) + (f" und {more} weitere" if more > 0 else "")
        try:
            sent = await self._send(MISSED.format(labels=text))
        except Exception:  # noqa: BLE001 — next round
            sent = False
        if sent:
            for _, job, _ in due:
                await asyncio.to_thread(self._duties.finish, "briefing", job, "missed")
            logger.warning(
                f"Server-Briefings nicht zugestellt (Frist vorbei): {', '.join(j for _, j, _ in due)}"
            )

    async def _one(self, slot: Slot, scheduled: datetime) -> bool:
        day, job = scheduled.date().isoformat(), key(slot, scheduled.date().isoformat())
        if await asyncio.to_thread(self._log.status, slot.name, day) in ("delivered", "skipped"):
            return False
        state = await asyncio.to_thread(self._duties.state, "briefing", job)
        if state is not None and state != "taken":
            return False  # the PC's, or over
        # taken earlier: the core's, whoever came since — else only if no PC was there (``take`` decides)
        if state is None and not await asyncio.to_thread(self._duties.core_may, "briefing", job, scheduled):
            return False
        if not await asyncio.to_thread(self._log.claim, slot.name, day, now=self._clock()):
            return False  # claimed and still running (another round), or done
        try:
            briefing = await asyncio.to_thread(self.build, slot, late=self._clock() - scheduled > LATE)
        except Exception as exc:  # noqa: BLE001 — type only; the claim runs out, the next tick tries again
            logger.warning(f"Server-Briefing nicht gebaut ({type(exc).__name__})")
            return False
        if self._clock() > scheduled + self._schedule.catch_up:
            return False  # building took until after the window: ``_missed`` takes it from here
        if not await asyncio.to_thread(self._duties.take, "briefing", job, scheduled):
            return False  # a PC asked or came in the very last moment: its job
        if self._kill.is_set():
            return False  # right before sending; the claim runs out, it comes after the stop is lifted
        try:
            sent = await self._send(_fit(briefing.telegram, self._note()))
        except Exception as exc:  # noqa: BLE001 — Telegram down/not paired: the claim runs out, retried
            logger.warning(f"Server-Briefing nicht gesendet ({type(exc).__name__})")
            sent = False
        if not sent:
            return False
        await asyncio.to_thread(self._duties.finish, "briefing", job, "sent")
        await asyncio.to_thread(self._log.confirm, slot.name, day, now=self._clock())
        logger.info(f"{slot.label} vom Server per Telegram (kein PC verbunden)")
        return True

    def _note(self) -> str:
        as_of = self._mirror.as_of() if self._mirror is not None else None
        if as_of is None:
            return SERVER_NOTE
        from .server_reminders import as_of_text

        return SERVER_NOTE_MIRROR.format(when=as_of_text(as_of, self._clock()))

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock
                logger.warning(f"Server-Briefings gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_S)

    def stop(self) -> None:
        self._stop.set()
