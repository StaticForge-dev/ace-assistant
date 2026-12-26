"""Telegram on the core, part 2 — the PC's half: a reminder the core sent by Telegram is said here (voice/HUD,
never a second Telegram, never stale, never in the Not-Aus), the agenda joins the core's entries with the PC's
calendar, Privat-Modus reaches the core. Plus: the reminder parser lives in the kernel, the reflex uses it."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from ace_desktop.reflex import fastpath
from ace_desktop.reflex.reminders import parse as reflex_parse
from ace_desktop.telegram_remote import TelegramRemote
from ace_desktop.voice.brain import VoiceState
from ace_kernel import reminders
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.reminders import BERLIN, date_bounds, day_bounds, day_label, day_text, entries_from
from test_telegram_remote import World  # rootdir-relative, like conftest imports


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Part2(World):
    def __init__(self) -> None:
        super().__init__()
        self.said: list[str] = []
        self.private = False
        self.calendar = Calendar(self.db)

        async def announce(text: str) -> None:
            self.said.append(text)

        def agenda(day: Any, theirs: list[Any]) -> str:
            start, end = date_bounds(day)
            label = day_label(day, datetime.now(BERLIN))
            return day_text(label, [*self.calendar.between(start, end), *entries_from(theirs, start, end)])

        self.remote = TelegramRemote(
            self.db, self.route, answer=self.answer, decide=self.decide, stop=self.stop,
            release=self.release, on_active=self.on_active, killswitch=self.kill,
            announce=announce, agenda=agenda, private=lambda: self.private,
        )  # fmt: skip
        from ace_desktop.core_link import DesktopInbox

        self.inbox = DesktopInbox(self.db, telegram=self.remote)

    def announce(self, args: dict[str, Any]) -> None:
        async def go() -> None:
            await self.inbox.dispatch(self._envelope("telegram.announce", args))
            for task in list(self.remote._announcing):  # noqa: SLF001 — spoken beside the dispatch
                await task

        asyncio.run(go())

    def _envelope(self, tool: str, args: dict[str, Any]) -> Any:
        from ace_kernel.link import make_envelope

        self.n += 1
        payload = {
            "id": f"tg-{self.n}", "tool": tool, "args": args, "target": "desktop", "job_id": None,
            "idempotency_key": f"tg-{self.n}",
            "provenance": [{"source": "noah", "ref": "telegram", "ts": "2026-10-19T10:00:00.000Z"}],
        }  # fmt: skip
        return make_envelope(
            kind="command", payload=payload, sender="core", recipient="desktop-noah", session_id="s",
            seq=self.n, envelope_id=f"e{self.n}",
        )  # fmt: skip


def test_the_core_s_reminder_is_said_here_by_voice_and_hud_never_sent_again() -> None:
    w = Part2()
    w.from_core("telegram.active", {"on": True, "activation": 1})
    w.announce({"text": "Erinnerung: Gym.", "at": _stamp(datetime.now(UTC))})
    assert w.said == ["Erinnerung: Gym."]
    assert w.local.sent == []  # no Telegram from the PC: the core sent it
    assert not [p for k, p in w.to_core() if p.get("tool") == "telegram.send"]
    assert w.db.query("SELECT COUNT(*) AS n FROM core_inbox")[0]["n"] == 0  # never stored, never repeated


def test_a_stale_announcement_or_one_in_the_not_aus_is_not_said() -> None:
    w = Part2()
    w.announce({"text": "Erinnerung: alt.", "at": _stamp(datetime.now(UTC) - timedelta(minutes=30))})
    w.announce({"text": "Erinnerung: kaputt.", "at": "gestern"})
    w.kill.trigger("test")
    w.announce({"text": "Erinnerung: Not-Aus.", "at": _stamp(datetime.now(UTC))})
    assert w.said == []


def test_the_agenda_joins_the_core_s_entries_with_this_pc_s_calendar() -> None:
    w = Part2()
    w.from_core("telegram.active", {"on": True, "activation": 1})
    start, _ = day_bounds("morgen", datetime.now(BERLIN))
    w.calendar.add_reminder("Trading Review", start + timedelta(hours=18))
    gym = start + timedelta(hours=15)
    w.from_core(
        "telegram.agenda",
        {
            "day": "morgen",
            "date": start.date().isoformat(),
            "text": "Was steht morgen an?",
            "entries": [
                {"at": gym.astimezone(UTC).isoformat(), "title": "Gym"},
                {"at": "kaputt", "title": "nie"},
                {"at": (start - timedelta(days=3)).isoformat(), "title": "anderer Tag"},
            ],
        },
    )
    asyncio.run(w.remote.drain())
    answers = [p["result"]["answer"] for k, p in w.to_core() if k == "command_result"]
    assert answers == ["Morgen: 15:00 Gym, 18:00 Trading Review."]
    assert w.heard == []  # not through the brain


def _reports(w: Part2) -> list[tuple[bool, int]]:
    return [
        (p["args"]["on"], int(p["args"]["rev"].split(":")[1]))
        for k, p in w.to_core()
        if p.get("tool") == "telegram.private"
    ]


def test_privat_modus_reaches_the_core_when_it_takes_over_and_on_every_change() -> None:
    w = Part2()
    w.private = True
    w.from_core("telegram.active", {"on": True, "activation": 1})
    assert _reports(w) == [(True, 0)]  # a snapshot when the core takes over
    state = VoiceState()
    state.listeners.append(w.remote.report_private)
    state.private = True
    state.private = True  # no change: no report
    state.private = False
    assert _reports(w) == [(True, 0), (True, 1), (False, 2)]


def test_privat_modus_is_not_reported_while_the_pc_polls_itself() -> None:
    w = Part2()
    w.remote.report_private(True)
    assert w.to_core() == []


def test_the_parser_lives_in_the_kernel_and_the_reflex_still_understands_it() -> None:
    call = reflex_parse("Erinnere mich morgen um 15 Uhr ans Gym")
    assert isinstance(call, fastpath.ToolCall) and call.tool == "calendar.remind"
    assert call.args == reminders.parse("Erinnere mich morgen um 15 Uhr ans Gym").args  # type: ignore[union-attr]
    assert call.args == {"text": "gym", "day": "morgen", "time": "15:00"}  # „ans Gym“ (PLAN §17)
    assert reflex_parse("Öffne YouTube") is None
    db = Database()
    moment = reminders.resolve({"text": "Gym", "day": "morgen", "time": "15:00"}, datetime.now(BERLIN))
    assert moment.hour == 15 and Calendar(db).add_reminder("Gym", moment).title == "Gym"


def test_an_agenda_that_waited_keeps_its_day_and_a_broken_one_says_so() -> None:
    w = Part2()
    w.from_core("telegram.active", {"on": True, "activation": 1})
    w.from_core("telegram.agenda", {"day": "heute", "date": "2026-01-05", "entries": [], "text": "x"})
    w.from_core("telegram.agenda", {"day": "heute", "date": "kaputt", "entries": [], "text": "y"})
    asyncio.run(w.remote.drain())
    answers = [p["result"]["answer"] for k, p in w.to_core() if k == "command_result"]
    assert answers == ["Am 5.1. steht nichts an.", "Das hat gerade nicht geklappt — bitte nochmal versuchen."]


def test_a_stop_between_dispatch_and_speaking_keeps_ace_silent() -> None:
    w = Part2()

    async def go() -> None:
        await w.inbox.dispatch(
            w._envelope("telegram.announce", {"text": "Erinnerung: Gym.", "at": _stamp(datetime.now(UTC))})
        )
        w.kill.trigger("test")  # the Not-Aus comes before the task runs
        for task in list(w.remote._announcing):  # noqa: SLF001
            await task

    asyncio.run(go())
    assert w.said == []


def test_a_stop_arriving_through_the_link_cancels_a_running_announcement_and_blocks_new_ones() -> None:
    import threading

    w = Part2()
    gate = threading.Event()
    real_stop = w.stop

    def slow_stop(reason: str) -> None:  # the worker thread is busy: applying the stop takes a while
        gate.wait(5)
        real_stop(reason)

    async def slow_announce(text: str) -> None:  # speaking takes a while
        await asyncio.sleep(1)
        w.said.append(text)

    w.remote._stop_ace = slow_stop  # noqa: SLF001
    w.remote._announce = slow_announce  # noqa: SLF001
    now = _stamp(datetime.now(UTC))

    async def go() -> None:
        await w.inbox.dispatch(w._envelope("telegram.announce", {"text": "Erinnerung: Gym.", "at": now}))
        await asyncio.sleep(0)  # Ace is speaking
        stopping = asyncio.create_task(w.inbox.dispatch(w._envelope("telegram.stop", {})))
        await asyncio.sleep(0.05)  # the stop waits for the worker; the kill flag is not set yet
        await w.inbox.dispatch(w._envelope("telegram.announce", {"text": "Erinnerung: neu.", "at": now}))
        gate.set()
        await stopping
        await asyncio.gather(*w.remote._announcing, return_exceptions=True)  # noqa: SLF001
        await asyncio.sleep(1.2)  # the loop lives on past the speaking time: no orphan speaks later

    asyncio.run(go())
    assert w.said == [] and w.kill.is_set()


def test_a_switch_while_the_pc_polls_itself_still_counts_for_the_next_takeover() -> None:
    w = Part2()
    w.from_core("telegram.active", {"on": True, "activation": 1})  # snapshot: off, revision 0
    w.from_core("telegram.active", {"on": False, "activation": 2})  # back to the PC's own bot
    w.private = True
    w.remote.report_private(True)
    w.from_core("telegram.active", {"on": True, "activation": 3})  # the core takes over again
    assert _reports(w) == [(False, 0), (True, 1)]  # the takeover reads the real state, newer revision


def test_a_not_aus_pressed_on_the_pc_while_an_announcement_is_prepared_ends_it() -> None:
    w = Part2()

    async def slow_announce(text: str) -> None:  # the voice is still being prepared
        await asyncio.sleep(0.5)
        w.said.append(text)

    w.remote._announce = slow_announce  # noqa: SLF001

    async def go() -> None:
        await w.inbox.dispatch(
            w._envelope("telegram.announce", {"text": "Erinnerung: Gym.", "at": _stamp(datetime.now(UTC))})
        )
        await asyncio.sleep(0.15)
        w.kill.trigger("Noah drückt Not-Aus am PC")  # local, not through the core
        await asyncio.gather(*w.remote._announcing, return_exceptions=True)  # noqa: SLF001

    asyncio.run(go())
    assert w.said == []


def test_run_unless_never_leaves_its_child_running_when_it_is_cancelled() -> None:
    from ace_kernel.reminders import run_unless

    effects: list[str] = []

    async def child() -> None:
        await asyncio.sleep(0.3)
        effects.append("gesprochen")

    async def go() -> None:
        outer = asyncio.create_task(run_unless(child(), lambda: False))
        await asyncio.sleep(0.05)
        outer.cancel()
        await asyncio.gather(outer, return_exceptions=True)
        await asyncio.sleep(0.5)

    asyncio.run(go())
    assert effects == []
