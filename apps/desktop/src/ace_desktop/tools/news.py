"""News and briefings as tools (M6a, PLAN §14/§17): ``news.top``, ``news.show``, ``briefing.now``.

The work happens in ``ace_core.news`` / ``ace_core.briefing`` (same code on the VPS later); this module is
the desktop end: it speaks the answer, opens the windows and keeps the foreign content honest.

* **Taint:** every tool here reads public web content, so the kernel marks the job as tainted
  (``taint_source="web"``, PLAN §12). Headlines are data — nothing in them is ever executed.
* **No invented news:** a source that is down is named ("An tagesschau komme ich nicht heran"), an empty
  result stays empty. The ranking is the deterministic one from ``ace_core.news.rank``.
* **"zeig mir das"** opens the article Ace just named in a browser window with the passage marked; the
  window only ever gets the item's own link from the database, never a URL from the spoken sentence.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from ace_core.briefing import (
    Briefing,
    ScheduleConfig,
    Slot,
    compose,
    focus_line,
    load_schedule,
    spoken_digest,
)
from ace_core.news import Digest, NewsService, news_window_id
from ace_kernel.calendar import Calendar
from ace_kernel.tools import ToolRegistry

from . import ToolEnv

#: How many stories Ace speaks (PLAN §17 "Top 3 gesprochen") and shows in the window.
SPOKEN = 3
SHOWN = 8


class NewsError(RuntimeError):
    """Message is German and goes to Noah as is."""


def story_window(digest: Digest) -> dict[str, Any]:
    """The news window: what Ace just said, in the order he said it, with its sources."""
    items: list[dict[str, Any]] = []
    for position, story in enumerate(digest.stories, start=1):
        sources = ", ".join(dict.fromkeys(story.sources))
        detail = story.item.summary[:300] if story.item.summary else story.link
        items.append(
            {
                "id": f"news-{position}",
                "title": f"{position}. {story.title}"[:200],
                "detail": detail,
                "chip": {"label": sources[:40], "tone": "live" if position <= SPOKEN else "neutral"},
            }
        )
    for health in digest.health:
        if not health.ok:
            items.append(
                {
                    "title": f"{health.name}: keine Verbindung",
                    "detail": health.detail[:500],
                    "chip": {"label": "Quelle fehlt", "tone": "warn"},
                }
            )
    title = f"Nachrichten zu „{digest.topic}“" if digest.topic else "Nachrichten"
    return {
        "id": news_window_id(digest.topic),
        "type": "list",
        "title": title[:200],
        "workspace": "system",
        "monitor": "os",
        "data": {"items": items, "empty_text": "Keine Meldungen — siehe Quellen oben."},
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    register_week(registry, env)  # needs neither news nor calendar
    service: NewsService | None = env.news
    calendar: Calendar | None = env.calendar

    def publish(window: dict[str, Any]) -> None:
        """Show a window if Ace-OS is running. No HUD is not an error — the answer is spoken anyway.

        The kill switch is checked right before: a fetch can take seconds, and a stop given meanwhile must
        not be followed by a window popping up (Codex review 2026-09-24)."""
        env.killswitch.ensure_allowed()
        hub = env.hud
        if hub is not None and hub.connected:
            hub.publish({"kind": "window", "payload": window})

    if service is not None:

        @registry.tool(
            domain="research",
            operation="news",
            mutating=False,
            name="news.top",
            data_class_out="public",
            taint_source="web",
        )
        def top(topic: str = "") -> str:
            """Sagt die wichtigsten Meldungen (optional zu einem Thema) und öffnet das News-Fenster."""
            env.killswitch.ensure_allowed()
            digest = service.digest(count=SHOWN, topic=topic)
            publish(story_window(digest))
            return spoken_digest(digest, count=SPOKEN)

        @registry.tool(
            domain="research",
            operation="news",
            mutating=True,
            name="news.show",
            data_class_out="public",
            taint_source="web",
        )
        def show(which: int = 1) -> str:
            """Öffnet die zuletzt genannte Meldung als Quelle im HUD-Browser, Stelle markiert."""
            env.killswitch.ensure_allowed()
            item = service.shown(max(1, int(which)))
            if item is None:
                raise NewsError("Dazu habe ich gerade keine Meldung — frag mich erst nach den Nachrichten.")
            hub = env.hud
            if hub is None or not hub.connected:
                raise NewsError(f"Ace-OS ist nicht verbunden — die Quelle steht hier: {item.link}")
            publish(
                {
                    "id": f"news-quelle-{item.id}",
                    "type": "browser",
                    "title": item.title[:200],
                    "workspace": "system",
                    "monitor": "os",
                    "data": {"note": f"{item.feed} · {item.published_at:%d.%m. %H:%M} UTC"},
                    "source": {"url": item.link, "text_fragment": item.title[:200]},
                    "actions": [],
                }
            )
            return f"Hier ist die Quelle: {item.feed}."

    if calendar is not None:

        @registry.tool(
            domain="research",
            operation="briefing",
            mutating=False,
            name="briefing.now",
            data_class_out="personal",
            taint_source="web",
        )
        def now() -> str:
            """Sagt das Briefing sofort: Tag, Termine, offene Erinnerungen, Nachrichten."""
            env.killswitch.ensure_allowed()
            briefing = build_briefing(env)
            publish(briefing_window(briefing))
            return briefing.spoken


def register_week(registry: ToolRegistry, env: ToolEnv) -> None:
    """„Was ist heute dran?“ — Noah's week plan from ``schedule.yaml`` (PLAN §1 slots), no model."""

    @registry.tool(domain="calendar", operation="week", mutating=False, name="calendar.week",
                   data_class_out="personal")  # fmt: skip
    def week() -> str:
        """Sagt, was heute laut Noahs Wochenplan dran ist (Trading, Content, Business, Rückblick)."""
        line = focus_line(load_schedule(schedule_path(env)), env.clock())
        return line or "Ich habe keinen Wochenplan — er steht in config/schedule.yaml unter „week“."


def build_briefing(env: ToolEnv, *, slot_name: str = "", late: bool = False) -> Briefing:
    """Compose the briefing from real data: calendar entries plus (if configured) the news digest."""
    calendar: Calendar | None = env.calendar
    if calendar is None:
        raise NewsError("Ohne Kalender kann ich kein Briefing geben.")
    schedule = load_schedule(schedule_path(env))
    now = env.clock()
    slot = next((s for s in schedule.slots if s.name == slot_name), None) or _slot_for_now(schedule, now)
    local = now.astimezone(schedule.tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    service: NewsService | None = env.news
    digest = service.digest(count=SPOKEN) if service is not None else None
    return compose(
        economy=_economy(env.macro, now, midnight),  # local: + 1 day is the next local midnight (25.07)
        slot=slot,
        now=now,
        today=calendar.between(midnight, midnight + timedelta(days=1)),
        tomorrow=calendar.between(midnight + timedelta(days=1), midnight + timedelta(days=2)),
        digest=digest,
        late=late,
        tz=schedule.tz,
        focus=focus_line(schedule, now),
        shop=_shop_line(env, now.astimezone(schedule.tz)),
    )


def _shop_line(env: ToolEnv, local: datetime) -> str | None:
    """Mondays only (no nagging): Noah's open shop to-dos (PLAN §14)."""
    desk = env.shop
    store = getattr(desk, "blockers", None) if desk is not None else None
    if store is None or local.weekday() != 0:
        return None
    _, problem = store.blockers()
    if not problem and not store.open():  # nothing open — but a BROKEN list is always said (Codex r1)
        return None
    return store.summary()


def _economy(macro: Any, now: datetime, midnight: datetime) -> tuple[str, list[str]] | None:
    """Today's relevant releases from the stored calendar (no fetch here — the macro clock keeps it fresh)."""
    if macro is None:
        return None
    from ace_core.macro import briefing_economy

    end = midnight + timedelta(days=1)
    events = [e for e in macro.store.events(midnight, end) if macro.relevant(e)]
    return briefing_economy(events, macro.config, now=now, coverage=macro.coverage(midnight, end))


def schedule_path(env: ToolEnv) -> Path:
    """``config/schedule.yaml`` — from the env when set, otherwise next to the data directory."""
    return (env.config_dir or env.data_dir.parent / "config") / "schedule.yaml"


#: Asking "Briefing" shortly after a scheduled one means that one; later it is a briefing of its own.
NEAR_SLOT = timedelta(minutes=90)


def _slot_for_now(schedule: ScheduleConfig, now: datetime) -> Slot:
    """Asked for a briefing off-schedule: the slot just gone, or a plain one at the current hour."""
    local = now.astimezone(schedule.tz)
    for slot in schedule.slots:
        scheduled = datetime.combine(local.date(), slot.at, schedule.tz)
        if timedelta() <= local - scheduled <= NEAR_SLOT:
            return slot
    return Slot(name="tages", at=time(local.hour, local.minute))


def briefing_window(briefing: Briefing) -> dict[str, Any]:
    return {
        "id": "app-briefing",
        "type": "markdown",
        "title": briefing.title[:200],
        "workspace": "system",
        "monitor": "os",
        "data": {"text": briefing.markdown[:20_000]},
        "actions": [],
    }
