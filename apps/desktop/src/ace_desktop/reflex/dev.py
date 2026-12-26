"""The Dev agent by voice or Telegram — whole sentences, no LLM (the order text stays whole).

„Dev-Auftrag: Das Wetter-Fenster soll auch die Luftfeuchtigkeit zeigen“ / „Programmier dir: …“ /
„Bau dir selbst: …“ → ``dev.start`` · „Zeig mir die Dev-Aufträge“ → ``dev.show_window``.

Spoken sentences carry no colon: „Programmier dir ein, dass …“ starts too, and
the goal is then Noah's whole sentence — never text a model wrote.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_ACE = r"^\s*(?:ace\s*[,:]?\s+)?"
_END = r"\s*[.!?]*\s*$"
_START = re.compile(
    _ACE + r"(?:dev[-\s]?auftrag|entwickler[-\s]?auftrag|programmier\w*\s+dir|bau\w*\s+dir\s+selbst"
    r"|änder\w*\s+deinen\s+(?:eigenen\s+)?code|aender\w*\s+deinen\s+(?:eigenen\s+)?code)\s*[:,]\s*"
    r"(?P<goal>.{12,2000}?)" + _END,
    re.I | re.S,
)
#: the same leads without „:“ or „,“ — a question („…?“) is no order
_SPOKEN = re.compile(
    _ACE + r"(?:bitte\s+)?(?P<goal>(?:(?:dev|entwickler)[-\s]?auftrag\s*[.!–-]"
    r"|programmier\w*\s+(?:(?:bitte|mal)\s+)*(?:dir|in\s+(?:dich|ace))\b"
    r"|änder\w*\s+(?:(?:bitte|mal)\s+)*deinen\s+(?:eigenen\s+)?code\b"
    r"|bau\w*\s+(?:(?:bitte|mal)\s+)*(?:in\s+(?:dich|ace)|dir\s+selbst)\b)"
    r"[^?]{12,2000}?)[.!\s]*$",
    re.I | re.S,
)
_NO = re.compile(r"\b(?:nicht|nichts|kein\w*|nie|niemals)\b", re.I)
_CLAUSE = re.compile(r",|\b(?:dass|damit|sodass)\b", re.I)
#: the same after „:“ / „,“ — only an outright refusal: „…: keine Uhrzeiten mehr“ stays an order
_REFUSAL = re.compile(r"^(?:bitte\s+)?(?:auf\s+(?:gar\s+)?keinen\s+fall|lieber\s+nicht|niemals)\b", re.I)
_SHOW = re.compile(
    _ACE + r"(?:zeig\w*(?:\s+mir)?\s+(?:die\s+)?(?:dev|entwickler)[-\s]?auftr(?:ä|ae)ge"
    r"|was\s+macht\s+der\s+dev[-\s]?agent)" + _END,
    re.I,
)


_REPAIR = re.compile(  # a yes word first (Codex r1: „behebe das bitte“ alone may be about a mail)
    _ACE + r"(?:ja|jo|jep|gerne?|okay|ok|klar|mach\s+das)\s*[,!.]?\s*"
    r"(?:(?:ja|gerne?|okay|ok|klar|bitte)\s*[,!.]?\s*)*"
    r"(?:reparier|beheb|fix|korrigier)\w*\s+(?:das|dich|es|(?:den|die|das|deinen|deine)\s+"
    r"(?:fehler|problem|bug)s?)(?:\s+(?:bitte|gerne?|selbst|selber|jetzt))*" + _END,
    re.I,
)


_EXACT = re.compile(_ACE + r"(?:ja\s*[,!]?\s*)?reparier\w*\s+(?:das|dich|es)(?:\s+bitte)?" + _END, re.I)


def parse(text: str) -> ToolCall | None:
    from .. import self_repair

    raw = (text or "").strip()
    watch = self_repair.current()
    # the rough yes only while a proposal waits — otherwise „behebe das“ may mean anything (the brain decides)
    if _EXACT.match(raw) or (_REPAIR.match(raw) and watch is not None and watch.pending()):
        return ToolCall("dev.repair", {})
    if _SHOW.match(raw):
        return ToolCall("dev.show_window", {})
    if m := _START.match(raw):
        goal = m.group("goal").strip()
        return None if _REFUSAL.match(goal) else ToolCall("dev.start", {"goal": goal})
    if m := _SPOKEN.match(raw):
        goal = m.group("goal").strip()
        if len(goal.split()) >= 5 and not _NO.search(_CLAUSE.split(goal, maxsplit=1)[0]):
            return ToolCall("dev.start", {"goal": goal})
    return None
