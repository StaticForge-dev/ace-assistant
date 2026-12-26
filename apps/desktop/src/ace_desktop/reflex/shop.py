"""Shop questions by voice or Telegram (M6c) — understood without the LLM, so shop data never reaches it.

Understood: „Zeig mir den Shop“ · „Gibt es neue Bestellungen?“ · „Wie viele Bestellungen sind offen?“ →
``shopify.overview`` (the shop window + counts) · „Mach die letzte Shop-Änderung rückgängig“ →
``shopify.undo``. Changing products, prices or discounts is NOT matched here (that needs the product and the
exact value — the subscription worker with the Shopify connector, M6i, or Noah in the HUD).
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_SHOP = re.compile(r"\b(?:shop|bestellung\w*|orders?)\b")  # not "Shopify": „Öffne Shopify“ opens the site
_LOOK = re.compile(
    r"\b(?:zeig\w*|oeffne\w*|öffne\w*|gibt|neue[ns]?|wie\s*viele|offen\w*|check\w*|pruef\w*|prüf\w*"
    r"|schau\w*|was|hab\w*|status|ueberblick|überblick)\b"
)
_UNDO = re.compile(r"\b(?:rückgängig|rueckgaengig|zurücknehmen|zuruecknehmen|undo)\b")
#: Codex 39.11: „nicht rückgängig“, „kann man das rückgängig machen?“, „falls …“ are no command — the
#: reflex leaves them to the brain (which asks), an undo runs only on a plain affirmative order
_NOT_AN_ORDER = re.compile(
    r"\b(?:nicht|kein\w*|nie|wenn|falls|ob|soll\w*|sollte\w*|kann|kannst|könnte\w*|koennte\w*|"
    r"würde\w*|wuerde\w*|geht|wie|was|warum|wieso)\b|\?"
)
#: r2: the WHOLE sentence is the order „(Ace,) (bitte) mach/nimm (die) (letzte) Shop-Änderung rückgängig/
#: zurück (bitte)“ — anything else („Mach eine Notiz: … wurde rückgängig gemacht“) is no undo
_UNDO_ORDER = re.compile(
    r"^(?:ace[,!]?\s+)?(?:bitte\s+)?(?:mache?|nimm)\s+(?:bitte\s+)?(?:die\s+|meine\s+)?(?:letzte\s+)?"
    r"(?:shop[-\s]?(?:änderung|aenderung)|(?:änderung|aenderung)\s+im\s+shop)\s+(?:bitte\s+)?"
    r"(?:rückgängig|rueckgaengig|zurück|zurueck)(?:\s+bitte)?[.!]?$"
)
_CHANGE = re.compile(r"\b(?:änder\w*|aender\w*|setz\w*|preis\w*|rabatt\w*|lösch\w*|loesch\w*|erstatt\w*)\b")


_BLOCKER_DONE = re.compile(
    r"^(?:ace[,!]?\s+)?(?:shop[-\s]?)?blocker\s+(?:ist\s+)?(?P<verb>erledigt|wieder\s+offen)[:\s]+(?P<what>[\w-]{3,30})[.!]?$"
)
_BLOCKERS = re.compile(
    r"^(?:ace[,!]?\s+)?(?:was\s+fehlt\s+(?:noch\s+)?(?:im|beim)\s+shop|(?:zeig\w*\s+(?:mir\s+)?)?(?:die\s+)?shop[-\s]?blocker)[?.!]?$"
)


def parse(text: str) -> ToolCall | None:
    raw = " ".join((text or "").lower().split())
    if m := _BLOCKER_DONE.match(raw):
        tool = "shopify.blocker_done" if m["verb"] == "erledigt" else "shopify.blocker_reopen"
        return ToolCall(tool, {"blocker": m["what"]})
    if _BLOCKERS.match(raw):
        return ToolCall("shopify.blockers", {})
    if not raw or not _SHOP.search(raw):
        return None
    if _UNDO.search(raw) and ("shop" in raw or "änderung" in raw or "aenderung" in raw):
        ordered = _UNDO_ORDER.match(raw) and not _NOT_AN_ORDER.search(raw)
        return ToolCall("shopify.undo", {}) if ordered else None
    if _CHANGE.search(raw) or not _LOOK.search(raw):
        return None
    return ToolCall("shopify.overview", {})
