"""Economic calendar as a tool.

``macro.calendar`` answers "Was steht heute an Wirtschaftsdaten an?" — spoken and as a table window. The work
is ``ace_core.macro`` (same code on the VPS later). Like the news tools, everything here is public web
content: the job is tainted (``taint_source="web"``), titles are data and never instructions.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from ace_core.macro import MacroEvent, MacroService, german_number, spoken_calendar
from ace_kernel.tools import ToolRegistry
from loguru import logger

from . import ToolEnv

RANGES = {"heute": "Heute", "morgen": "Morgen", "uebermorgen": "Übermorgen", "woche": "Diese Woche"}
_IMPACT_DE = {
    "High": "hoch",
    "Medium": "mittel",
    "Low": "niedrig",
    "Holiday": "Feiertag",
    "Non-Economic": "–",
}
_DAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")


class MacroError(RuntimeError):
    """Message is German and goes to Noah as is."""


def span(which: str, now: datetime, service: MacroService) -> tuple[datetime, datetime, str]:
    """ "heute" / "morgen" / "uebermorgen" / "woche" → [start, end) in Noah's day boundaries (his time zone,
    summer/winter time included) plus the spoken label. "woche" is the calendar week Monday to Sunday."""
    key = (which or "heute").strip().lower().replace("ü", "ue")
    if key not in RANGES:
        raise MacroError("Heute, morgen, übermorgen oder diese Woche?")
    local = now.astimezone(service.config.tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if key == "woche":
        monday = midnight - timedelta(days=local.weekday())
        return monday, monday + timedelta(days=7), RANGES[key]
    offset = {"heute": 0, "morgen": 1, "uebermorgen": 2}[key]
    return midnight + timedelta(days=offset), midnight + timedelta(days=offset + 1), RANGES[key]


def calendar_window(
    events: list[MacroEvent],
    label: str,
    service: MacroService,
    note: str,
    actuals: dict[str, str] | None = None,
) -> dict[str, Any]:
    tz = service.config.tz
    known = actuals or {}
    rows = [
        [
            f"{_DAYS[e.at.astimezone(tz).weekday()]} {e.at.astimezone(tz):%d.%m. %H:%M}",
            e.country,
            e.title,
            _IMPACT_DE.get(e.impact, e.impact),
            german_number(e.forecast) if e.forecast else "–",
            german_number(e.previous) if e.previous else "–",
            known.get(e.id, "–"),
        ]
        for e in events[:200]
    ]
    return {
        "id": "app-makro",
        "type": "table",
        "title": f"Wirtschaftskalender — {label}"[:200],
        "workspace": "trading",
        "monitor": "os",
        "data": {
            "columns": [
                {"key": "zeit", "label": "Zeit"},
                {"key": "land", "label": "Währung"},
                {"key": "termin", "label": "Termin"},
                {"key": "wirkung", "label": "Wichtigkeit"},
                {"key": "prognose", "label": "Prognose"},
                {"key": "vorwert", "label": "Vorwert"},
                {"key": "ist", "label": "Ist (offiziell)"},
            ],
            "rows": rows,
            "empty_text": f"Keine Termine. {note}"[:200],
        },
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }


RADAR_OFF = "Das Makro-Radar ist gerade aus — es ist beim Start nicht hochgekommen (steht im Log)."


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    service: MacroService | None = env.macro
    if service is None:
        return  # no config/macro.yaml (or disabled): no tool, no placeholder

    def publish(window: dict[str, Any]) -> None:
        env.killswitch.ensure_allowed()  # the fetch can take seconds — a stop meanwhile wins
        hub = env.hud
        if hub is not None and hub.connected:
            hub.publish({"kind": "window", "payload": window})

    @registry.tool(
        domain="research",
        operation="macro",
        mutating=False,
        name="macro.calendar",
        data_class_out="public",
        taint_source="web",
    )
    def calendar(range: str = "heute", alle: bool = False) -> str:  # noqa: A002 — the spoken word
        """Wirtschaftskalender (Forex Factory): „heute“, „morgen“, „uebermorgen“ oder „woche“. Nennt die
        wichtigen
        USD/EUR-Termine mit Uhrzeit, Prognose und Vorwert — einen Ist-Wert nur aus offizieller Quelle (BLS,
        Fed) — und öffnet eine Tabelle.
        ``alle`` zeigt im Fenster auch die weniger wichtigen Termine."""
        env.killswitch.ensure_allowed()
        now = env.clock()
        start, end, label = span(range, now, service)
        relevant = service.events(start, end)
        shown = service.events(start, end, everything=True) if alle else relevant
        health = service.health()
        coverage = service.coverage(start, end)
        if range == "woche":  # spoken: what is still ahead this week; the window keeps the whole week
            relevant = [e for e in relevant if e.at >= now]
            label = "Diese Woche noch"
        scope = ", ".join(service.config.currencies)
        note = f"Gezeigt: {scope}, Wichtigkeit {', '.join(service.config.impacts)} (config/macro.yaml)."
        actuals: dict[str, str] = {}
        if env.radar is not None:
            try:  # optional: the calendar is answered without official values rather than not at all
                actuals = env.radar.official_values([e.id for e in shown])
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Offizielle Ist-Werte nicht lesbar: {exc}")
        publish(calendar_window(shown, label, service, "" if alle else note, actuals))
        return spoken_calendar(
            relevant,
            label,
            service.config,
            health,
            with_day=range == "woche",
            coverage=coverage,  # said independently of the source's health (Codex review, round 2)
            cover=service.cover(),
            actuals=actuals,
        )

    radar = env.radar

    @registry.tool(
        domain="research", operation="macro", mutating=False, name="macro.record", data_class_out="public"
    )
    def record() -> str:
        """Aces eigene Makro-Trefferquote je Termin-Art (Prognose bei T+0, Auswertung bei T+60)."""
        from ace_core.macro_views import MIN_SCORED, record_window

        if radar is None:
            return RADAR_OFF
        env.killswitch.ensure_allowed()
        publish(record_window(radar))
        total = radar.calibration()
        scored, hits = total["directional"], total["hits"]
        if scored < MIN_SCORED:
            return (
                f"Noch zu wenig ausgewertete Prognosen mit Richtung — {scored} von mindestens "
                f"{MIN_SCORED}. "
                "Die Tabelle ist offen."
            )
        return f"{hits} von {scored} Prognosen mit Richtung lagen richtig. Details in der Tabelle."

    @registry.tool(
        domain="research",
        operation="macro",
        mutating=False,
        name="macro.reaction",
        data_class_out="public",
        taint_source="web",
    )
    def reaction(kind: str = "") -> str:
        """Chart: wie BTC und ETH auf den letzten wichtigen US-Termin reagiert haben (−30 bis +60 Minuten);
        ``kind`` = cpi, nfp, fomc, pce, bip, ezb … für genau diese Veröffentlichung."""
        from ace_core.macro_views import FAMILY_WORDS, reaction_window
        from ace_core.prices import binance_closes

        env.killswitch.ensure_allowed()
        word = (kind or "").strip().lower()
        family = FAMILY_WORDS.get(word) if word else None
        if word and family is None:
            return "Diesen Termin kenne ich nicht — CPI, NFP, Fed, PCE, BIP oder EZB."
        if radar is None:
            return RADAR_OFF
        now = env.clock()
        release = radar.latest_official(now, family)
        if release is None:
            which = f"zu {word.upper()} " if word else ""
            return f"Es gibt {which}noch keinen Termin mit offiziellem Wert."
        publish(reaction_window(release, now, binance_closes))
        return "Der Chart zum letzten Termin ist offen."
