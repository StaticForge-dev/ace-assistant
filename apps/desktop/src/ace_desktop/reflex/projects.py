"""The Auftrags-Agent by voice or Telegram — whole sentences, no LLM.

„Auftrag: Recherchiere …“ / „Neuer Auftrag: …“ / „Ace, Projekt: …“ → ``projects.plan`` · „Los“ / „Leg los“ /
„Starte den Auftrag“ → ``projects.start`` · „Brich den Auftrag ab“ / „Auftrag abbrechen“ →
``projects.cancel`` · „Zeig mir die Aufträge“ → ``projects.show``. A big task said without „Auftrag:“
reaches the voice brain, which may call ``projects.plan`` itself (``voice/brain_tools.py``)."""

from __future__ import annotations

import re

from .fastpath import ToolCall

_ACE = r"^\s*(?:ace\s*[,:]?\s+)?"
_END = r"\s*[.!?]*\s*$"
_PLAN = re.compile(
    _ACE + r"(?:neuer\s+|großer\s+|grosser\s+)?(?:auftrag|projekt)"
    r"(?:\s*[:,.]\s*|\s+(?!(?:abbrechen|abbruch|starten|start|los|stopp?|zeigen|anzeigen|status|von|vom|"
    r"ist|war|wird|läuft|laeuft|lief|fertig|erledigt|gestern|heute|morgen|wie|was|wo|wann|ab|beenden)\b))"
    r"(?P<goal>.{12,2000}?)" + _END,
    re.I | re.S,
)
_START = re.compile(
    _ACE + r"(?:(?:und\s+)?los|leg\s+los|auftrag\s+(?:starten|los)|starte?\s+(?:den\s+)?auftrag)" + _END, re.I
)
_CANCEL = re.compile(
    _ACE + r"(?:brich\s+(?:den\s+)?auftrag\s+ab|auftrag\s+abbrechen|stopp?\s+(?:den\s+)?auftrag)" + _END, re.I
)
_SHOW = re.compile(
    _ACE + r"(?:zeig\w*(?:\s+mir)?\s+(?:die\s+|meine\s+)?(?:aufträge|auftraege|projekte)"
    r"|welche\s+aufträge\s+(?:laufen|gibt\s+es|hast\s+du))" + _END,
    re.I,
)


def parse(text: str) -> ToolCall | None:
    raw = (text or "").strip()
    if _SHOW.match(raw):
        return ToolCall("projects.show", {})
    if _CANCEL.match(raw):
        return ToolCall("projects.cancel", {})
    if _START.match(raw):
        return ToolCall("projects.start", {})
    if m := _PLAN.match(raw):
        return ToolCall("projects.plan", {"goal": m.group("goal").strip()})
    return None
