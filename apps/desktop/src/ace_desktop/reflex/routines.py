"""Routines by voice or Telegram — whole sentences, no LLM (PLAN §10).

„Nimm eine Routine auf: Morgen“ / „Nimm die Routine Morgen auf“ → ``routines.record`` · „Routine fertig“
→ ``routines.save`` · „Aufnahme verwerfen“ → ``routines.discard`` · „Starte die Routine Morgen“ / „Spiel
die Routine Morgen ab“ → ``routines.play`` · „Lösche die Routine Morgen“ → ``routines.delete`` · „Zeig
mir die Routinen“."""

from __future__ import annotations

import re

from .fastpath import ToolCall

_ACE = r"^\s*(?:ace\s*[,:]?\s+)?"
_END = r"\s*[.!?]*\s*$"
_RECORD = re.compile(
    _ACE + r"(?:(?:nimm|zeichne)\s+(?:eine\s+|die\s+)?routine\s+(?:auf\s*[:,]?\s*(?:namens\s+)?(?P<a>.+?)|"
    r"(?:namens\s+)?(?P<b>.+?)\s+auf)|routine\s+aufnehmen\s*[:,]?\s*(?P<c>.+?))" + _END,
    re.I,
)
_SAVE = re.compile(
    _ACE + r"(?:routine\s+(?:fertig|speichern|ende)|aufnahme\s+(?:fertig|beenden|speichern)"
    r"|speicher\w*\s+(?:die\s+)?routine)" + _END,
    re.I,
)
_DISCARD = re.compile(_ACE + r"(?:aufnahme|routine)\s+verwerfen" + _END, re.I)
_PLAY = re.compile(
    _ACE
    # the particle belongs to ITS verb only: „Starte die Routine Licht aus“ = „Licht aus“ (Codex 34.08)
    + r"(?:spiel\w*\s+(?:die\s+|meine\s+)?routine\s+(?P<a>.+?)(?:\s+ab)?"
    r"|führ\w*\s+(?:die\s+|meine\s+)?routine\s+(?P<b>.+?)(?:\s+aus)?"
    r"|(?:starte?|mach\w*)\s+(?:die\s+|meine\s+)?routine\s+(?P<c>.+?)"
    r"|routine\s+(?P<d>.+?)\s+(?:starten|abspielen))" + _END,
    re.I,
)
_DELETE = re.compile(_ACE + r"lösch\w*\s+(?:die\s+)?routine\s+(?P<a>.+?)" + _END, re.I)
_SHOW = re.compile(
    _ACE
    + r"(?:zeig\w*(?:\s+mir)?\s+(?:die\s+|meine\s+)?routinen|welche\s+routinen\s+(?:hast\s+du|gibt\s+es))"
    + _END,
    re.I,
)


_COMPOUND = re.compile(r"\b(?:und|dann|danach|sowie|oder)\b|[,;]", re.I)


def _name(m: re.Match[str]) -> str | None:
    """The routine's name — or None when the sentence goes on („… und öffne Spotify“): that is more than a
    name, and the other reflexes / the brain must see it whole (Codex)."""
    name = next(g for g in m.groups() if g).strip(" „“\"'")
    if _COMPOUND.search(name) or len(name.split()) > 4:
        return None
    return name


def parse(text: str) -> ToolCall | None:
    raw = (text or "").strip()
    if _SHOW.match(raw):
        return ToolCall("routines.show", {})
    if _SAVE.match(raw):
        return ToolCall("routines.save", {})
    if _DISCARD.match(raw):
        return ToolCall("routines.discard", {})
    for pattern, tool in (
        (_RECORD, "routines.record"),
        (_DELETE, "routines.delete"),
        (_PLAY, "routines.play"),
    ):
        if (m := pattern.match(raw)) and (name := _name(m)):
            return ToolCall(tool, {"name": name})
    return None
