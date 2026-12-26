"""Analytics + revenue as kernel tools (M6e, PLAN §14/§17).

* ``analytics.revenue`` — the revenue window (chart or honest "keine Daten"); spoken: no amounts.
* ``analytics.videos`` — the video window (YouTube Analytics when connected, else "nicht verbunden").
* ``revenue.add`` — Noah books income himself (content, website deals …).
* ``analytics.time`` — the „Zeitaufwand“ window (hours per day: trading/content/business) + one spoken line.
* ``analytics.add_time`` — Noah adds time himself („Trag 2 Stunden Trading ein“).

None of them is offered to the voice brain.
"""

from __future__ import annotations

from typing import Any

from ace_kernel.tools import ToolRegistry

from . import Spoken, ToolEnv


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    desk: Any = env.analytics
    if desk is None:
        return

    def show(window: dict[str, Any]) -> bool:
        hub = env.hud
        if hub is None or not hub.connected:
            return False
        env.killswitch.ensure_allowed()
        hub.publish({"kind": "window", "payload": window})
        return True

    @registry.tool(domain="analytics", operation="read", mutating=False, data_class_out="sensitive")
    def revenue(days: int = 7, period: str = "") -> str:
        """Zeigt das Umsatz-Fenster: letzte N Tage oder period = today | week (ab Mo) | month (ab dem 1.)."""
        shown = show(desk.revenue_window(days, period=period))
        return Spoken("Das Umsatz-Fenster ist offen." if shown else "Ace-OS ist nicht verbunden.")

    @registry.tool(domain="analytics", operation="read_videos", mutating=False, data_class_out="personal")
    def videos(days: int = 28) -> str:
        """Zeigt das Video-Fenster (Aufrufe, Wiedergabezeit, Abonnenten, eigene Posts)."""
        shown = show(desk.video_window(days))
        return Spoken("Das Video-Fenster ist offen." if shown else "Ace-OS ist nicht verbunden.")

    if getattr(desk, "comments", None) is not None:

        @registry.tool(domain="analytics", operation="read_videos", mutating=False, data_class_out="personal")
        def ig_comments() -> str:
            """Zeigt die neuesten Instagram-Kommentare im HUD (die Texte nur dort — fremde Worte)."""
            shown = show(desk.comments.window())
            return Spoken("Die Instagram-Kommentare sind offen." if shown else "Ace-OS ist nicht verbunden.")

    @registry.tool(domain="revenue", operation="add", mutating=True, data_class_out="sensitive")
    def add(amount: str, source: str, note: str = "", day: str = "") -> str:
        """Trägt eine Einnahme ein (Quelle: content, website, shop, sonstiges; Datum JJJJ-MM-TT oder leer)."""
        return Spoken(desk.add_income(amount, source, note, day))

    if desk.time_log is None:
        return
    from ..time_log import watching_text

    @registry.tool(domain="analytics", operation="time", mutating=False, data_class_out="personal")
    def time(days: int = 7, period: str = "") -> str:
        """Zeigt den Zeitaufwand (Trading/Content/Business, Stunden pro Tag): letzte N Tage oder period."""
        watching = watching_text(desk.tracking) if desk.tracking is not None else ""
        shown = show(desk.time_log.window(days, period=period, watching=watching))
        line = desk.time_log.summary(days, period=period)
        return Spoken(line if shown else f"{line} Ace-OS ist nicht verbunden.")

    @registry.tool(domain="analytics", operation="add_time", mutating=True, data_class_out="personal")
    def add_time(amount: str, unit: str, area: str, day: str = "") -> str:
        """Trägt Zeit ein: amount, unit (stunden|minuten), area (trading|content|business), day optional."""
        return Spoken(desk.time_log.add_said(amount, unit, area, day))
