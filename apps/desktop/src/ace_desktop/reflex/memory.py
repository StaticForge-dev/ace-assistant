"""Ace's memory by voice or Telegram — whole sentences, no LLM.

„Merk dir, dass ich montags ins Gym gehe“ / „Merk dir: mein Lieblingsessen ist Pasta“ / „Speicher im
Gedächtnis: …“ / „Nimm … ins Gedächtnis“ → ``memory.remember`` ·
„Was weißt du über mich?“ / „Zeig mir dein Gedächtnis“ / „Was hast du dir gemerkt?“ → ``memory.show_window``.
Forgetting is a click in the HUD window (it names exactly one entry). „Merk dir mein Passwort …“ →
``memory.no_secrets``: the sentence never becomes a tool argument, never reaches the brain or the audit log.
"""

from __future__ import annotations

import re

from ..tools.memory import looks_like_credential
from .fastpath import ToolCall

_REMEMBER = re.compile(
    r"^\s*(?:ace\s*[,:]?\s+)?merk\s+dir\s*(?:[:,]\s*|\s+)(?:bitte\s+)?(?:,\s*)?(?:dass\s+)?(?P<text>.{3,})$",
    re.I | re.S,
)
_INTO_LEAD = re.compile(
    r"^\s*(?:ace\s*[,:]?\s+)?(?:speicher\w*|schreib\w*|nimm|pack\w*|leg\w*|trag\w*)\s+(?:bitte\s+)?"
    r"(?:ins|in\s+(?:dein|das)|im|in\s+deinem)\s+ged(?:ä|ae)chtnis\s*(?:[:,]\s*|\s+)(?:dass\s+)?(?P<text>.{3,})$",
    re.I | re.S,
)
_INTO_TAIL = re.compile(
    r"^\s*(?:ace\s*[,:]?\s+)?(?:speicher\w*|schreib\w*|nimm|pack\w*|leg\w*|trag\w*|mach\w*)\s+(?:bitte\s+)?"
    r"(?P<text>.{3,}?)\s+(?:ins|in\s+(?:dein|das))\s+ged(?:ä|ae)chtnis(?:\s+(?:auf|ein))?\s*[.!]*\s*$",
    re.I | re.S,
)
_POINTER = re.compile(r"^(?:das|dies|dieses|es|den|die|alles|davon|daran)\b", re.I)
_SHOW = re.compile(
    r"^\s*(?:ace\s*[,:]?\s+)?(?:was\s+wei(?:ß|ss)t\s+du\s+(?:alles\s+)?(?:über|ueber)\s+mich"
    r"|zeig\w*(?:\s+mir)?\s+(?:dein|das)\s+ged(?:ä|ae)chtnis"
    r"|was\s+hast\s+du\s+dir\s+(?:alles\s+)?gemerkt)\s*[?.!]*\s*$",
    re.I,
)


_FILLER = {"das", "dies", "es", "bitte", "hier", "mal", "doch", "jetzt", "gerade"}


def parse(text: str) -> ToolCall | None:
    raw = (text or "").strip()
    if _SHOW.match(raw):
        return ToolCall("memory.show_window", {})
    match = _REMEMBER.match(raw) or _INTO_LEAD.match(raw)
    if match is None and (tail := _INTO_TAIL.match(raw)) is not None:
        if looks_like_credential(tail.group("text")):  # never handed to the brain either (Codex)
            return ToolCall("memory.no_secrets", {})
        if _POINTER.match(tail.group("text").strip()):
            return None  # „mach das mit Amazon ins Gedächtnis“: only the brain knows what „das“ is
        match = tail
    if match is not None:
        fact = match.group("text").strip(" .!")
        words = [w for w in fact.lower().split() if w not in _FILLER]
        if looks_like_credential(fact):  # before the filler rule: „merk dir die PIN“ is no fact either
            return ToolCall("memory.no_secrets", {})
        if len(words) < 2:  # „Merk dir das“ names no fact — the brain may ask what is meant
            return None
        return ToolCall("memory.remember", {"text": fact})
    return None
