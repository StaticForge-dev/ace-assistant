"""Messages to Noah's Telegram by voice — whole sentences, no LLM (live test 2026-10-14).

„Schick mir über Telegram: Gym um 18 Uhr“ / „Schreib mir per Telegram, dass …“ / „Telegram-Nachricht: …“
→ ``telegram.send`` with the rest of the sentence, verbatim. „Schick mir eine Nachricht über Telegram“
without words → a short greeting (Noah's own test sentence). Anything vaguer („schick mir das Ergebnis
per Telegram“) is left to the brain, which knows the conversation and has the same tool.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

GREETING = "Hallo Noah, hier ist Ace. Telegram funktioniert."
_LEAD = r"^\s*(?:(?:hey\s+)?ace\s*[,:]?\s+)?(?:kannst\s+du\s+)?"
_VIA = r"(?:über|ueber|per|auf|in|bei|via|mit)\s+telegram"
_SEND = re.compile(
    _LEAD
    + r"(?:schick|send|schreib)\w*\s+(?:du\s+)?mir\s+(?:bitte\s+)?(?:mal\s+)?(?:eine?\s+)?(?:kurze?\s+)?"
    r"(?:nachricht\s+)?"
    + _VIA
    + r"(?:\s+(?:eine?\s+)?nachricht)?\s*(?:[:,]\s*|\s+)(?:dass\s+)?(?P<text>.{2,}?)"
    r"\s*$",
    re.I | re.S,
)
_LABEL = re.compile(_LEAD + r"telegram[- ]?nachricht\s*[:,]\s*(?P<text>.{2,}?)\s*$", re.I | re.S)
_BARE = re.compile(
    _LEAD
    + r"(?:schick|send|schreib)\w*\s+(?:du\s+)?mir\s+(?:bitte\s+)?(?:mal\s+)?(?:eine?\s+)?(?:kurze?\s+)?"
    r"(?:test)?nachricht\s+" + _VIA + r"(?:\s+bitte)?\s*[?.!]*\s*$",
    re.I,
)
#: a message that only points back („das“, „den Plan“) needs the conversation — the brain's job
_POINTER = re.compile(r"^(?:das|dies|es|den|die|dem|davon|alles|darüber|darueber)\b", re.I)


def parse(raw: str) -> ToolCall | None:
    if _BARE.match(raw):
        return ToolCall("telegram.send", {"text": GREETING})
    hit = _LABEL.match(raw) or _SEND.match(raw)
    if hit is None:
        return None
    text = hit["text"].strip()
    if _POINTER.match(text) or len(text) < 2:
        return None
    return ToolCall("telegram.send", {"text": text})
