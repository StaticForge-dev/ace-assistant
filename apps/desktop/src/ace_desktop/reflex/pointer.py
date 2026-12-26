"""Clicking and typing by sentence (M2b) — understood without the LLM, like reminders.

Noah names the target, Ace finds it on the screen: „Klick auf Speichern“, „Tipp Hallo Welt“,
„Drück strg+s“, „Scroll runter“, „Mach ein Bild vom Bildschirm“. The sentence is taken verbatim
after the verb, so „klick auf Datei und Speichern unter“ stays ONE target instead of being split.

Nothing is guessed: an unknown key name („drück den grünen Knopf“) produces no reflex at all, so the
sentence falls through to the brain or the operator loop instead of pressing something random.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_LEAD = r"^(?:ace[,.]?\s+)?(?:bitte\s+)?"
_FILLER = r"(?:mal\s+|bitte\s+|jetzt\s+|kurz\s+)*"

_CLICK = re.compile(
    _LEAD + r"(?:klick|klicke|klicken|drueck|drücke?)\s+" + _FILLER + r"auf\s+(?:den\s+|die\s+|das\s+)?"
    r"(?P<what>.+?)\s*[.!?]?$",
    re.I,
)
_TYPE = re.compile(_LEAD + r"(?:tipp|tippe|tipp\s+ein)\s+" + _FILLER + r"(?P<text>.+?)\s*$", re.I)
_TYPE_IN = re.compile(_LEAD + r"gib\s+(?P<text>.+?)\s+ein\s*[.!?]?$", re.I)
_KEY = re.compile(
    _LEAD + r"(?:drueck|drücke?|druecke|taste)\s+" + _FILLER + r"(?:die\s+|auf\s+)?"
    r"(?P<keys>[a-z0-9äöü]+(?:\s*\+\s*[a-z0-9äöü]+){0,3})\s*(?:taste)?\s*[.!?]?$",
    re.I,
)
_SCROLL = re.compile(
    _LEAD
    + r"(?:scroll|scrolle|scrollen|blaetter|blättere?)\s+"
    + _FILLER
    + r"(?:nach\s+)?(?P<direction>hoch|runter|oben|unten|links|rechts)\s*[.!?]?$",
    re.I,
)
_SHOT = re.compile(
    _LEAD + r"(?:mach\s+)?" + _FILLER + r"(?:ein\s+)?(?:screenshot|bildschirmfoto|"
    r"(?:bild|foto)\s+(?:vom|von\s+dem)\s+bildschirm)\s*[.!?]?$",
    re.I,
)

_DIRECTIONS = {"hoch": "hoch", "oben": "hoch", "runter": "runter", "unten": "runter",
               "links": "links", "rechts": "rechts"}  # fmt: skip


def parse(text: str) -> ToolCall | None:
    """One sentence → one screen action, or ``None`` when no rule matches exactly."""
    raw = " ".join((text or "").split())
    if not raw:
        return None
    if _SHOT.match(raw):
        return ToolCall("screen.shot", {})
    if m := _SCROLL.match(raw):
        return ToolCall("input.scroll", {"direction": _DIRECTIONS[m["direction"].lower()]})
    if m := _KEY.match(raw):
        keys = re.sub(r"\s*\+\s*", "+", m["keys"].strip().lower())
        if _known_keys(keys):  # "drück enter" yes, "drück den Knopf" no — never guess a key
            return ToolCall("input.key", {"keys": keys})
    if m := _CLICK.match(raw):
        what = m["what"].strip()
        if what:
            return ToolCall("input.click_on", {"what": what})
    for pattern in (_TYPE_IN, _TYPE):
        if (m := pattern.match(raw)) and m["text"].strip():
            return ToolCall("input.type", {"text": m["text"].strip()})
    return None


def _known_keys(combo: str) -> bool:
    from ..tools.hands import InputError, parse_keys  # noqa: PLC0415 — ctypes module, loaded on demand

    try:
        parse_keys(combo)
    except InputError:
        return False
    return True
