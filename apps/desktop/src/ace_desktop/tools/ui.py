"""``ui.open_window`` (M4, PLAN §11): Ace opens its own windows in Ace-OS, driven by data.

The window is validated against the protocol ``Window`` before it leaves the desktop; the HUD validates it
again (zod) including the per-type data schema. No HUD connected → an honest error, never a silent success.
"""

from __future__ import annotations

import uuid
from typing import Any

from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window
from pydantic import ValidationError

from . import ToolEnv

_FULL_WORDS = frozenset({"voll", "ganz", "full", "uebernehmen", "übernehmen", "zu", "zumachen"})
_SIDE_WORDS = frozenset({"neben", "side", "links", "zweiter", "zweitbildschirm", "hochkant"})


class UiError(RuntimeError):
    """Message is German and goes to Noah as is."""


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    @registry.tool(domain="ui", operation="side_screen", mutating=True, name="ui.side_screen")
    def side_screen(mode: str) -> str:
        """Legt fest, wie Ace den zweiten Bildschirm benutzt.

        „schweben“ (Standard): Noahs eigene Programme laufen dort weiter, Aces Fenster schweben nur
        halbdurchsichtig darüber, Klicks gehen durch. „voll“: Ace übernimmt den Bildschirm ganz —
        **erst fragen** („Soll ich Bildschirm 2 übernehmen?“) und nur nach Noahs Ja aufrufen.
        """
        wanted = "full" if mode.strip().lower() in _FULL_WORDS else "float"
        env.killswitch.ensure_allowed()
        hub = env.hud
        if hub is None or not hub.connected:
            raise UiError("Ace-OS ist nicht verbunden — das HUD läuft gerade nicht.")
        if hub.publish({"kind": "side.mode", "payload": {"mode": wanted}}) == 0:
            raise UiError("Das HUD hat die Umschaltung nicht angenommen — Verbindung prüfen.")
        return (
            "Ich übernehme den zweiten Bildschirm."
            if wanted == "full"
            else "Der zweite Bildschirm gehört wieder dir — ich schwebe nur darüber."
        )

    @registry.tool(domain="ui", operation="open_window", mutating=False, name="ui.open_window")
    def open_window(  # noqa: A002
        type: str,
        title: str,
        data: dict[str, Any],
        workspace: str = "system",
        screen: str = "haupt",
    ) -> str:
        """Öffnet ein Fenster im Ace-OS mit echten Daten.

        type: stats, list, table, chart, log, markdown oder calendar. workspace: trading, content, business
        oder system.
        screen: „haupt“ (Standard — immer nehmen, wenn Noah nichts sagt) oder „neben“, wenn er das Fenster
        ausdrücklich auf dem zweiten Bildschirm haben will („links“, „auf den anderen Bildschirm“).
        data je type (keine erfundenen Zahlen — fehlt ein Wert: value null + reason):
        stats {figures: [{label, value, unit?, trend?: up|down|flat, reason?}]} ·
        list {items: [{title, detail?}]} ·
        table {columns: [{key, label, numeric?}], rows: [[Zelle je Spalte]]} ·
        chart {kind: line|bar|area, categories: [...], series: [{name, values: [...]}]} ·
        log {lines: [{ts ISO-UTC, level: info|warn|error, text}]} · markdown {text} ·
        calendar {days: [{date "JJJJ-MM-TT", label, today?, entries: [{kind: event|reminder|timer, title,
        at? "HH:MM", until? "HH:MM", detail?, past?}]}], now? "HH:MM"} — Zeiten immer in Noahs Zeitzone
        """
        try:
            window = Window.model_validate(
                {
                    "id": f"win-{uuid.uuid4().hex[:12]}",
                    "type": type,
                    "title": title,
                    "workspace": workspace,
                    "monitor": "side" if screen in _SIDE_WORDS else "os",
                    "data": data,
                    "actions": [],
                }
            )
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first["loc"]) or "Fenster"
            raise UiError(f"Fenster ungültig ({where}): {first['msg']}") from None
        hub = env.hud
        if hub is None or not hub.connected:
            raise UiError("Ace-OS ist nicht verbunden — das HUD läuft gerade nicht.")
        if hub.publish({"kind": "window", "payload": window.model_dump(mode="json", exclude_none=True)}) == 0:
            raise UiError("Ace-OS hat das Fenster nicht angenommen — Verbindung prüfen.")
        wo = " auf dem Nebenschirm" if window.monitor == "side" else ""
        return f"Fenster „{window.title}“{wo} geöffnet."
