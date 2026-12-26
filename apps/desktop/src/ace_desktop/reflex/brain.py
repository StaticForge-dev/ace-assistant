"""The vault run by voice or Telegram (M6f) — without the LLM.

„Mach den Brain-Lauf“ / „Mach den täglichen Brain-Lauf“ / „Starte den Brain-Lauf“ → ``brain.maintain``.
Complete sentences only, so „Mach den Brain-Lauf-Ordner auf“ is not a vault run.
„Zeig mir den Ideen-Backlog“ / „Welche Video-Ideen gibt es?“ → ``content.ideas``.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_LEAD = re.compile(r"^(?:ace|sir)[,!]?\s+", re.I)
_RUN = re.compile(
    r"^(?:mach\w*|start\w*|führ\w*|fuehr\w*)\s+(?:den\s+|jetzt\s+den\s+)?(?:täglichen\s+|taeglichen\s+)?"
    r"(?:brain|gehirn|vault)[-\s]?lauf(?:\s+(?:aus|jetzt))?$",
    re.I,
)


_IDEAS = re.compile(
    r"^(?:zeig\w*(?:\s+mir)?|öffne\w*|oeffne\w*)\s+(?:den\s+|die\s+|meinen\s+|meine\s+)?"
    r"(?:ideen[-\s]?backlog|clip[-\s]?ideen|video[-\s]?ideen)$"
    r"|^(?:welche|was\s+für|was\s+fuer)\s+(?:clip|video)[-\s]?ideen\s+(?:gibt\s+es|habe\s+ich|hab\s+ich)$",
    re.I,
)


_BRAIN = r"(?:ai[-\s]?)?(?:brain|gehirn|vault)"
#: only commands (Codex r4: „Speicherplatz im Brain ist knapp“ is a statement, not a note)
_VERB = r"(?:schreibe?|notiere?|trage?|speichere?|packe?|lege?|merke?\s+dir)"
_NOTE_LEAD = re.compile(
    rf"^{_VERB}\s+(?:bitte\s+)?"
    rf"(?:ins|in\s+(?:das|mein|dein)|im|in\s+meinem|in\s+deinem)\s+{_BRAIN}(?:\s+ein(?=\s*[:,]))?\s*(?:[:,]\s*|\s+)"
    r"(?:dass\s+)?(?P<text>.+)$",
    re.I | re.S,
)
_NOTE_TAIL = re.compile(
    rf"^{_VERB}\s+(?:bitte\s+)?(?P<text>.+?)\s+"
    rf"(?:ins|im|in\s+(?:das|mein|dein|meinem|deinem))\s+{_BRAIN}(?:\s+(?:ein|rein|ab))?$",
    re.I | re.S,
)


def parse_note(text: str) -> ToolCall | None:
    """Before the memory reflex: „Merk dir im Brain …“ goes to the vault, not to Ace's memory."""
    raw = _LEAD.sub("", " ".join((text or "").split()).strip(" .!?"))
    note = _NOTE_LEAD.match(raw) or _NOTE_TAIL.match(raw)
    return ToolCall("brain.write", {"text": note["text"].strip(" ,:")}) if note else None


_TIMES = {"einmal": 1, "zweimal": 2, "dreimal": 3, "viermal": 4, "fünfmal": 5, "fuenfmal": 5, "sechsmal": 6}
_RUNS = re.compile(
    r"^(?:arbeite|lerne|recherchiere)\s+(?:jeden\s+tag\s+)?(?P<n>\d|einmal|zweimal|dreimal|viermal|fünfmal|fuenfmal"
    r"|sechsmal)\s*(?:x|×|mal)?\s+(?:am|pro|jeden)\s+tag(?:\s+(?:am|an\s+deinem|an\s+meinem|im)\s+"
    r"(?:ai[-\s]?)?(?:brain|gehirn|vault))?$",
    re.I,
)
_ADD = re.compile(
    r"^(?:lerne|lern)\s+(?:bitte\s+)?(?:mehr|auch|ab\s+jetzt)\s+(?:über|ueber|zu)\s+(?P<t>.{3,80})$", re.I
)
_DROP = re.compile(
    r"^(?:lerne|lern)\s+nichts\s+mehr\s+(?:über|ueber|zu)\s+(?P<t>.{3,80})$"
    r"|^hör\s+auf,?\s+(?:über\s+)?(?P<t2>.{3,80}?)\s+zu\s+lernen$",
    re.I,
)
_SHOW_PLAN = re.compile(r"^(?:was|worüber|woruber)\s+(?:lernst\s+du|lernt\s+(?:das|mein|dein)\s+"
                        r"(?:brain|gehirn))"
                        r"(?:\s+gerade|\s+jeden\s+tag)?$", re.I)  # fmt: skip


def parse_plan(raw: str) -> ToolCall | None:
    if m := _RUNS.match(raw):
        n = m["n"].lower()
        return ToolCall("brain.plan", {"runs_per_day": int(n) if n.isdigit() else _TIMES[n]})
    if m := _DROP.match(raw):
        return ToolCall("brain.plan", {"remove_topic": (m["t"] or m["t2"]).strip(" ,")})
    if m := _ADD.match(raw):
        return ToolCall("brain.plan", {"add_topic": m["t"].strip(" ,")})
    return ToolCall("brain.plan", {}) if _SHOW_PLAN.match(raw) else None


def parse(text: str) -> ToolCall | None:
    raw = _LEAD.sub("", " ".join((text or "").split()).strip(" .!?"))
    if note := parse_note(raw):
        return note
    if planned := parse_plan(raw):
        return planned
    if _IDEAS.match(raw):  # „Zeig mir den Ideen-Backlog“ / „Welche Video-Ideen gibt es?“
        return ToolCall("content.ideas", {})
    return ToolCall("brain.maintain", {}) if _RUN.match(raw) else None
