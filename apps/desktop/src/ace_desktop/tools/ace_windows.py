"""``windows.read`` — Ace reads his own Ace-OS windows.

* Every window the HUD can build, as plain text (titles, details, figures) — never the edit forms.
* ``data_class_out="sensitive"`` (mail, shop, trading, revenue …): the voice brain routes the read round to
  Claude only (``providers.yaml``), never a free model. ``taint_source="tool"``: some windows hold foreign
  text (mails, news, web results), so the job is tainted from here on, and the voice brain offers no further
  tool after a read (``brain_tools.READS``).
"""

from __future__ import annotations

from typing import Any

from ace_kernel.tools import ToolRegistry

READ_MAX = 12_000
NAMES = {
    "auftraege": "projects", "auftrag": "projects", "projekte": "projects",
    "dev": "dev", "dev-auftraege": "dev", "selbstreparatur": "dev",
    "trading": "trading", "trades": "trading", "paper": "trading",
    "mail": "mail", "mails": "mail", "postfach": "mail", "e-mail": "mail",
    "shop": "shop", "shopify": "shop", "bestellungen": "shop",
    "umsatz": "revenue", "einnahmen": "revenue", "geld": "revenue",
    "videos": "videos", "video-zahlen": "videos", "aufrufe": "videos",
    "kommentare": "ig-comments", "instagram-kommentare": "ig-comments",
    "content": "content", "posts": "content",
    "nachrichten": "news", "news": "news",
    "kalender": "calendar", "termine": "calendar",
    "gedaechtnis": "memory", "erinnerungen": "memory",
    "leads": "crm", "crm": "crm", "kunden": "crm",
    "lead-vorschlaege": "leadscout", "lead-recherche": "leadscout",
    "demo": "demo", "demo-websites": "demo",
    "konnektoren": "connectors", "agenten": "agents", "routinen": "routines",
    "system": "system", "aktivitaet": "activity", "rueckblick": "review", "wochenrueckblick": "review",
    "antwortzeit": "latency", "latenz": "latency",
    "makro": "macroweek", "makro-woche": "macroweek", "makro-reaktion": "macroreaction",
    "makro-werte": "macrorecord",
}  # fmt: skip
FORMS = frozenset({"memoryedit", "crmedit"})
_SKIP = frozenset({"id", "tone", "type", "workspace", "monitor", "kind", "icon", "actions", "fields"})
_UMLAUT = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def app_for(name: str, known: set[str]) -> str | None:
    key = " ".join(name.lower().translate(_UMLAUT).replace("fenster", "").split()).replace(" ", "-")
    app = NAMES.get(key, key)
    return app if app in known and app not in FORMS else None


def window_text(window: dict[str, Any]) -> str:
    """Every visible string of a window, in reading order (no ids, tones or buttons)."""
    lines: list[str] = []

    def walk(value: Any, key: str = "") -> None:
        if key in _SKIP:
            return
        if isinstance(value, str):
            text = " ".join(value.split())
            if text and (not lines or lines[-1] != text):
                lines.append(text)
        elif isinstance(value, int | float) and not isinstance(value, bool):
            lines.append(f"{key}: {value}" if key else str(value))
        elif isinstance(value, dict):
            for k, v in value.items():
                walk(v, str(k))
        elif isinstance(value, list):
            for v in value:
                walk(v, key)

    walk(window.get("title", ""))
    walk(window.get("data", {}))
    return "\n".join(lines)[:READ_MAX]


def register(registry: ToolRegistry, apps: Any) -> None:
    if apps is None:
        return

    @registry.tool(
        domain="ui", operation="read", mutating=False, data_class_out="sensitive", taint_source="tool",
        name="windows.read",
    )  # fmt: skip
    def read(fenster: str) -> str:
        """Liest, was in einem von Aces eigenen Fenstern steht (z. B. Aufträge, Dev, Trading, Mail, Shop,
        Umsatz, Videos, Nachrichten, Kalender, Gedächtnis, Leads, Konnektoren, Agenten, System)."""
        known = set(apps.names)
        app = app_for(fenster, known)
        if app is None:
            raise LookupError(f"Ein Fenster „{fenster[:40]}“ habe ich nicht.")
        return f"Fenster „{app}“:\n" + window_text(apps.build(app))
