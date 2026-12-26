"""Codex round 25 (calendar, reminders, briefings, news — M6a): on time across DST, never stuck or silent."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from ace_kernel import reminders
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.reminders import ReminderClock

from .conftest import FakeClock

BERLIN = ZoneInfo("Europe/Berlin")
OFF = SimpleNamespace(is_set=lambda: False)


def test_one_hour_before_stays_one_hour_across_the_spring_change(clock: FakeClock) -> None:  # 25.01
    clock.now = datetime(2026, 3, 29, 0, 0, tzinfo=UTC)
    cal = Calendar(Database(), clock=clock)
    start = datetime(2026, 3, 29, 3, 30, tzinfo=BERLIN)  # 01:30 UTC, the night the clocks jump
    entry = cal.add_event("Flug", start, remind_before=timedelta(hours=1))
    assert entry.remind_at == datetime(2026, 3, 29, 0, 30, tzinfo=UTC)


def test_a_reminder_cancelled_while_another_goes_out_is_not_said(clock: FakeClock) -> None:  # 25.03
    cal = Calendar(Database(), clock=clock)
    first = cal.add_reminder("A", clock.now)
    second = cal.add_reminder("B", clock.now)
    said: list[str] = []

    async def voice(text: str) -> None:
        said.append(text)
        cal.cancel(second.id if said == [text] and "A" in text else first.id)

    assert asyncio.run(ReminderClock(cal, [voice], clock=clock, killswitch=OFF).tick()) == 1
    assert len(said) == 1 and "A" in said[0]


def test_a_hanging_channel_never_blocks_the_others(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:  # 25.04
    monkeypatch.setattr(reminders, "DELIVERY_TIMEOUT_S", 0.05)
    cal = Calendar(Database(), clock=clock)
    cal.add_reminder("Gym", clock.now)
    got: list[str] = []

    async def hangs(text: str) -> None:
        await asyncio.Event().wait()

    async def telegram(text: str) -> None:
        got.append(text)

    assert asyncio.run(ReminderClock(cal, [hangs, telegram], clock=clock, killswitch=OFF).tick()) == 1
    assert got


def test_a_broken_round_does_not_end_the_clock(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:  # 25.05
    monkeypatch.setattr(reminders, "MAX_SLEEP_S", 0.1)
    cal = Calendar(Database(), clock=clock)
    rc = ReminderClock(cal, [], clock=clock, killswitch=OFF)
    rounds: list[int] = []

    async def tick() -> int:
        rounds.append(1)
        if len(rounds) == 1:
            raise RuntimeError("database is locked")
        rc.stop()
        return 0

    rc.tick = tick  # type: ignore[method-assign]
    asyncio.run(asyncio.wait_for(rc.run(), 5))
    assert len(rounds) == 2


def test_feed_text_cannot_make_its_own_link() -> None:  # 25.09
    from ace_core.briefing import _md_label, _md_link

    label = _md_label("Update](https://evil.example) [Quelle")
    assert "[" not in label and "]" not in label
    assert _md_link("https://t.de/a b)c") == "https://t.de/a%20b%29c"


def test_the_server_note_survives_a_long_briefing() -> None:  # 25.08
    from ace_core.server_briefing import MAX_TEXT, _fit

    text = _fit("x" * 10_000, "Vom Server (PC aus).")
    assert len(text) <= MAX_TEXT and text.endswith("Vom Server (PC aus).") and "gekürzt" in text
    assert _fit("kurz", "N") == "kurz\n\nN"


def test_today_ends_at_the_next_berlin_midnight_on_the_autumn_change() -> None:  # 25.07
    from ace_core.macro import MacroConfig
    from ace_desktop.tools.news import _economy

    asked: list[Any] = []
    macro = SimpleNamespace(
        store=SimpleNamespace(events=lambda start, end: asked.append((start, end)) or []),
        relevant=lambda e: True,
        config=MacroConfig(),
        coverage=lambda start, end: "none",
    )
    midnight = datetime(2026, 10, 25, tzinfo=BERLIN)  # this day has 25 hours
    _economy(macro, midnight + timedelta(hours=10), midnight)
    start, end = asked[0]
    assert end.astimezone(UTC) - start.astimezone(UTC) == timedelta(hours=25)


def test_cancelled_while_the_first_channel_runs_the_next_channel_stays_quiet(clock: FakeClock) -> None:  # r2
    cal = Calendar(Database(), clock=clock)
    entry = cal.add_reminder("Gym", clock.now)
    got: list[str] = []

    async def voice(text: str) -> None:
        cal.cancel(entry.id)
        raise ConnectionError("Stimme aus")

    async def telegram(text: str) -> None:
        got.append(text)

    assert asyncio.run(ReminderClock(cal, [voice, telegram], clock=clock, killswitch=OFF).tick()) == 0
    assert got == []


@pytest.mark.parametrize("content", [b"\xff\xfe kaputt", b"briefings: 1\n"])
def test_a_broken_schedule_means_no_briefings(tmp_path: Any, content: bytes) -> None:  # 25.06 r2
    from ace_core.briefing import load_schedule

    path = tmp_path / "schedule.yaml"
    path.write_bytes(content)
    assert load_schedule(path).slots == ()


@pytest.mark.parametrize("content", [b"briefings: false\n", b"[]\n", b""])
def test_false_looking_schedules_are_logged_too(tmp_path: Any, content: bytes) -> None:  # 25.06 r3
    from ace_core.briefing import load_schedule
    from loguru import logger

    path = tmp_path / "schedule.yaml"
    path.write_bytes(content)
    seen: list[str] = []
    sink = logger.add(seen.append, level="ERROR")
    try:
        assert load_schedule(path).slots == ()
    finally:
        logger.remove(sink)
    assert seen
