"""M6a news by voice: the reflex understands the sentence, the tools answer with real data (PLAN §17).

Scenario §17 end to end, without network: "Was passiert gerade in Deutschland?" → top 3 spoken + news
window · "zeig mir das" → browser window with the source and the passage to mark.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core.news import Feed, Fetched, Item, NewsConfig, NewsService, NewsStore
from ace_desktop import assistant
from ace_desktop.reflex import fastpath
from ace_desktop.reflex.news import parse
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import news as news_tools
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"
NOW = datetime(2026, 9, 22, 10, 0, tzinfo=UTC)
TAGESSCHAU = Feed("tagesschau", "https://www.tagesschau.de/index~rss2.xml", weight=1.3)


def item(title: str, minutes_ago: int = 20) -> Item:
    return Item(
        id=f"id-{abs(hash(title)) % 10**8}",
        feed="tagesschau",
        title=title,
        link=f"https://www.tagesschau.de/{abs(hash(title)) % 10**8}.html",
        summary="Zusammenfassung.",
        published_at=NOW - timedelta(minutes=minutes_ago),
    )


# --- the sentence ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sentence",
    [
        "Was gibt's Neues?",
        "Ace, was gibt es Neues?",
        "Was passiert gerade in Deutschland?",
        "Was ist heute passiert?",
        "Nachrichten",
        "Die wichtigsten Nachrichten bitte",
        "Zeig mir die Schlagzeilen",
        "Gibt's was Neues?",
    ],
)
def test_news_questions_are_understood(sentence: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "news.top" and call.args == {}


def test_a_topic_is_carried_over_verbatim() -> None:
    call = parse("Was gibt's Neues zu Bitcoin?")
    assert call is not None and call.args == {"topic": "bitcoin"}
    assert parse("Nachrichten zu Gaza bitte").args == {"topic": "gaza"}


@pytest.mark.parametrize(
    ("sentence", "which"),
    [
        ("Zeig mir das", 1),
        ("Zeig mir die Quelle", 1),
        ("Zeig mir die zweite Meldung", 2),
        ("Mach die dritte auf", 3),
        ("Zeig mir Nummer 2", 2),
        ("Zeig mir mehr dazu", 1),
    ],
)
def test_show_requests_are_understood(sentence: str, which: int) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "news.show" and call.args == {"which": which}


@pytest.mark.parametrize("sentence", ["Briefing", "Gib mir mein Briefing", "Brief mich", "Morgenbriefing"])
def test_briefing_requests_are_understood(sentence: str) -> None:
    call = parse(sentence)
    assert call is not None and call.tool == "briefing.now"


@pytest.mark.parametrize(
    "sentence",
    [
        "Das",
        "Öffne YouTube",
        "Erinner mich an die Nachrichten um 20 Uhr",
        "Was kostet Bitcoin?",
        "Schreib eine Mail mit den News an Tom",
        "",
    ],
)
def test_everything_else_is_left_to_the_brain(sentence: str) -> None:
    assert parse(sentence) is None


def test_the_reflex_prefers_a_reminder_over_the_news() -> None:
    targets = assistant.load_targets(CONFIG)
    hit = fastpath.match("Erinner mich morgen um 10 an die Nachrichten", targets)
    assert hit is not None and hit is not fastpath.STOP
    assert [c.tool for c in hit] == ["calendar.remind"]
    hit = fastpath.match("Was gibt's Neues?", targets)
    assert [c.tool for c in hit] == ["news.top"]


# --- the tools ---------------------------------------------------------------------------------------


class FakeHub:
    """Stands in for the HUD: remembers what Ace would have shown."""

    connected = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def publish(self, message: dict[str, Any]) -> int:
        self.sent.append(message)
        return 1

    @property
    def windows(self) -> list[dict[str, Any]]:
        return [m["payload"] for m in self.sent if m["kind"] == "window"]


def build(tmp_path: Path, *, items: tuple[Item, ...] = (), hub: Any = None, connected: bool = True):  # noqa: ANN201
    db = Database(tmp_path / "desktop.db")
    service = NewsService(
        NewsConfig(feeds=(TAGESSCHAU,)),
        NewsStore(db),
        clock=lambda: NOW,
        fetch=lambda feed, **_: Fetched(feed, items=items),
    )
    if hub is None:
        hub = FakeHub()
    hub.connected = connected
    env = ToolEnv(
        policy=None,
        killswitch=KillSwitch(tmp_path / "kill.json"),
        data_dir=tmp_path,
        hud=hub,
        news=service,
        calendar=Calendar(db, clock=lambda: NOW),
        clock=lambda: NOW,
        config_dir=CONFIG,
    )
    registry = ToolRegistry()
    news_tools.register(registry, env)
    return registry, env, hub


def call(registry: ToolRegistry, name: str, **args: Any) -> str:
    return registry.get(name).fn(**args)


def test_news_top_speaks_three_and_shows_a_valid_window(tmp_path: Path) -> None:
    registry, _env, hub = build(
        tmp_path,
        items=(
            item("Bundestag beschließt Haushalt"),
            item("Hochwasser an der Elbe", 50),
            item("Neue CPU", 80),
        ),
    )
    spoken = call(registry, "news.top")
    assert spoken.startswith("Die wichtigsten Meldungen: Erstens: Bundestag beschließt Haushalt")
    window = hub.windows[-1]
    Window.model_validate(window)
    assert window["id"] == "app-news" and window["type"] == "list"
    assert window["data"]["items"][0]["title"].startswith("1. Bundestag")


def test_a_dead_source_is_named_in_the_window_and_out_loud(tmp_path: Path) -> None:
    db = Database(tmp_path / "desktop.db")
    service = NewsService(
        NewsConfig(feeds=(TAGESSCHAU,)),
        NewsStore(db),
        clock=lambda: NOW,
        fetch=lambda feed, **_: Fetched(feed, error="HTTP 500"),
    )
    env = ToolEnv(
        policy=None,
        killswitch=KillSwitch(tmp_path / "kill.json"),
        data_dir=tmp_path,
        hud=FakeHub(),
        news=service,
        clock=lambda: NOW,
        config_dir=CONFIG,
    )
    registry = ToolRegistry()
    news_tools.register(registry, env)
    spoken = call(registry, "news.top")
    assert "nicht heran" in spoken
    titles = [i["title"] for i in env.hud.windows[-1]["data"]["items"]]
    assert titles == ["tagesschau: keine Verbindung"]


def test_show_opens_the_source_as_a_browser_window_with_the_passage(tmp_path: Path) -> None:
    registry, _env, hub = build(tmp_path, items=(item("Bundestag beschließt Haushalt"), item("Zweite", 40)))
    call(registry, "news.top")
    spoken = call(registry, "news.show", which=2)
    window = hub.windows[-1]
    Window.model_validate(window)
    assert window["type"] == "browser"
    assert window["source"]["url"].startswith("https://www.tagesschau.de/")
    assert window["source"]["text_fragment"] == "Zweite"
    assert "Quelle" in spoken


def test_show_without_a_previous_digest_says_so(tmp_path: Path) -> None:
    registry, _env, hub = build(tmp_path, items=(item("Egal"),))
    with pytest.raises(news_tools.NewsError, match="keine Meldung"):
        call(registry, "news.show", which=1)
    assert hub.windows == []


def test_show_without_a_hud_hands_over_the_link_instead_of_failing_silently(tmp_path: Path) -> None:
    registry, _env, _hub = build(tmp_path, items=(item("Bundestag beschließt Haushalt"),))
    call(registry, "news.top")
    _hub.connected = False
    with pytest.raises(news_tools.NewsError, match="https://www.tagesschau.de/"):
        call(registry, "news.show", which=1)


def test_the_news_tools_are_tainted_and_public() -> None:
    registry = ToolRegistry()
    news_tools.register(registry, ToolEnv(policy=None, killswitch=None, data_dir=Path("."), news=object()))
    for name in ("news.top", "news.show"):
        spec = registry.get(name)
        assert spec.taint_source == "web" and spec.data_class_out == "public"
    assert registry.get("news.top").mutating is False
    assert registry.get("news.show").mutating is True


def test_without_feeds_there_are_no_news_tools(tmp_path: Path) -> None:
    registry = ToolRegistry()
    news_tools.register(
        registry, ToolEnv(policy=None, killswitch=None, data_dir=tmp_path, news=None, calendar=None)
    )
    # no placeholders: no news tools — only the week plan, which needs neither feeds nor a calendar
    assert list(registry._tools) == ["calendar.week"]  # noqa: SLF001


# --- briefing ------------------------------------------------------------------------------------------


def test_briefing_now_speaks_and_opens_a_markdown_window(tmp_path: Path) -> None:
    registry, env, hub = build(tmp_path, items=(item("Bundestag beschließt Haushalt"),))
    env.calendar.add_event("Call mit Kunde", datetime(2026, 9, 22, 16, 0, tzinfo=UTC))
    spoken = call(registry, "briefing.now")
    assert "Call mit Kunde" in spoken and "Bundestag" in spoken
    window = hub.windows[-1]
    Window.model_validate(window)
    assert window["id"] == "app-briefing" and window["type"] == "markdown"
    assert "## Heute" in window["data"]["text"]


def test_a_briefing_off_schedule_uses_the_fitting_greeting(tmp_path: Path) -> None:
    registry, _env, hub = build(tmp_path)  # 12:00 Berlin: neither 10:00 nor 18:30
    spoken = call(registry, "briefing.now")
    assert spoken.startswith("Guten Tag, Noah.")
    assert hub.windows[-1]["title"].startswith("Tages-Briefing")


def test_the_briefing_is_personal_because_it_holds_noahs_appointments(tmp_path: Path) -> None:
    registry, _env, _hub = build(tmp_path)
    assert registry.get("briefing.now").data_class_out == "personal"


def test_no_window_pops_up_after_a_stop_given_during_the_fetch(tmp_path: Path) -> None:
    from ace_kernel.killswitch import KillSwitchActive

    registry, env, hub = build(tmp_path, items=(item("Bundestag beschließt Haushalt"),))
    real = env.news.digest

    def slow_digest(**kwargs: Any) -> Any:
        digest = real(**kwargs)
        env.killswitch.trigger("Ace stopp")
        return digest

    env.news.digest = slow_digest
    with pytest.raises(KillSwitchActive):
        call(registry, "news.top")
    assert hub.windows == []
