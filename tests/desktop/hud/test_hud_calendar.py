"""M6a calendar window: real entries → protocol Window, Noah's time zone, no invented days."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ace_desktop.hud.apps import HudApps
from ace_desktop.hud.calendar_window import calendar_window
from ace_desktop.hud.hub import HudHub
from ace_desktop.reflex.reminders import BERLIN
from ace_kernel import build_kernel
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[3] / "config"


class FakeSocket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_str(self, data: str) -> None:
        import json

        self.sent.append(json.loads(data))


def _kernel(tmp_path: Path):  # noqa: ANN202
    return build_kernel(
        config_dir=CONFIG,
        data_dir=None,
        host="desktop",
        chain="hud-calendar",
        registry=ToolRegistry(),
        home=tmp_path,
    )


def _calendar(tmp_path: Path, now: datetime) -> Calendar:
    return Calendar(Database(tmp_path / "cal.db"), clock=lambda: now)


NOW = datetime(2026, 9, 22, 9, 41, tzinfo=BERLIN)


def test_window_is_valid_and_covers_a_week() -> None:
    window = calendar_window([], NOW)
    Window.model_validate(window)
    days = window["data"]["days"]
    assert [d["date"] for d in days][:2] == ["2026-09-22", "2026-09-23"]
    assert len(days) == 7
    assert days[0]["today"] is True and "Heute" in days[0]["label"]
    assert "Morgen" in days[1]["label"] and days[1].get("today") is not True
    assert window["data"]["now"] == "09:41" and window["id"] == "app-calendar"


def test_entries_land_on_their_local_day_with_wall_clock_times(tmp_path: Path) -> None:
    calendar = _calendar(tmp_path, NOW.astimezone(UTC))
    calendar.add_reminder("Trading Review", datetime(2026, 9, 22, 10, 0, tzinfo=BERLIN))
    calendar.add_event("Call mit Kunde", datetime(2026, 9, 23, 14, 30, tzinfo=BERLIN))
    start = NOW.replace(hour=0, minute=0)
    entries = calendar.between(start, start + timedelta(days=7))
    days = calendar_window(entries, NOW)["data"]["days"]
    assert [(e["at"], e["title"], e["kind"]) for e in days[0]["entries"]] == [
        ("10:00", "Trading Review", "reminder")
    ]
    assert [(e["at"], e["kind"]) for e in days[1]["entries"]] == [("14:30", "event")]


def test_a_late_evening_utc_entry_stays_on_the_berlin_day(tmp_path: Path) -> None:
    calendar = _calendar(tmp_path, NOW.astimezone(UTC))
    calendar.add_reminder("Nachtschicht", datetime(2026, 9, 22, 22, 30, tzinfo=UTC))
    start = NOW.replace(hour=0, minute=0)
    days = calendar_window(calendar.between(start, start + timedelta(days=7)), NOW)["data"]["days"]
    assert days[0]["entries"] == []
    assert days[1]["entries"][0]["at"] == "00:30"


def test_entries_already_gone_are_marked_past(tmp_path: Path) -> None:
    calendar = _calendar(tmp_path, NOW.astimezone(UTC))
    calendar.add_reminder("Vorbei", datetime(2026, 9, 22, 8, 0, tzinfo=BERLIN))
    calendar.add_reminder("Kommt noch", datetime(2026, 9, 22, 18, 0, tzinfo=BERLIN))
    start = NOW.replace(hour=0, minute=0)
    entries = calendar_window(calendar.between(start, start + timedelta(days=7)), NOW)["data"]["days"][0][
        "entries"
    ]
    assert entries[0]["past"] is True
    assert "past" not in entries[1]


def test_entries_outside_the_window_are_dropped_not_invented() -> None:
    from ace_kernel.calendar import Entry

    far = Entry("cal-x", "event", "Später", datetime(2026, 12, 24, 18, 0, tzinfo=BERLIN), None)
    days = calendar_window([far], NOW)["data"]["days"]
    assert all(day["entries"] == [] for day in days)
    Window.model_validate(calendar_window([far], NOW))


def test_naive_time_is_refused() -> None:
    import pytest

    with pytest.raises(ValueError, match="Zeitzone"):
        calendar_window([], datetime(2026, 9, 22, 9, 41))


def test_dock_button_opens_the_calendar_only_when_there_is_one(tmp_path: Path) -> None:
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    assert "calendar" not in apps.names  # no calendar attached → not offered
    assert asyncio.run(apps.open("calendar")) is False
    apps.use_calendar(_calendar(tmp_path, datetime.now(UTC)))
    assert asyncio.run(apps.open("calendar")) is True
    assert socket.sent[-1]["payload"]["id"] == "app-calendar"
    assert socket.sent[-1]["payload"]["type"] == "calendar"
    assert asyncio.run(apps.action("app-calendar", "refresh")) is True
    assert len(socket.sent) == 2


def test_dock_button_news_shows_the_same_digest_as_the_voice(tmp_path: Path) -> None:
    from ace_core.news import Feed, Fetched, Item, NewsConfig, NewsService, NewsStore
    from ace_kernel.db import Database

    now = datetime(2026, 9, 22, 10, 0, tzinfo=UTC)
    feed = Feed("tagesschau", "https://www.tagesschau.de/index~rss2.xml")
    story = Item("i1", "tagesschau", "Bundestag beschließt Haushalt", "https://www.tagesschau.de/a", "", now)
    service = NewsService(
        NewsConfig(feeds=(feed,)),
        NewsStore(Database(tmp_path / "news.db")),
        clock=lambda: now,
        fetch=lambda f, **_: Fetched(f, items=(story,)),
    )
    kernel, hub, socket = _kernel(tmp_path), HudHub(), FakeSocket()
    hub.add(socket)
    apps = HudApps(kernel, hub, checks=lambda: [])
    assert asyncio.run(apps.open("news")) is False  # no feeds configured → not offered
    apps.use_news(service)
    assert asyncio.run(apps.open("news")) is True
    window = socket.sent[-1]["payload"]
    assert window["id"] == "app-news" and window["type"] == "list"
    assert window["data"]["items"][0]["title"] == "1. Bundestag beschließt Haushalt"
    assert asyncio.run(apps.action("app-news", "refresh")) is True
