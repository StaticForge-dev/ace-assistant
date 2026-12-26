"""Approvals by voice: Ace asks "Soll ich das für dich tun?",
Noah answers ja or nein.

The parser is deliberately strict and checks NO before YES: any refusing word anywhere wins ("ja, nein,
lieber nicht" is a no), and a yes counts only when the WHOLE sentence is a yes ("ja, mach das, bitte").
Everything else ("ja, aber öffne erst YouTube") is no answer at all — the question is dropped, the HUD card
stays, and the sentence runs as a normal command. The decision itself goes through the kernel's
``ApprovalStore`` (nonce, expiry, single use) exactly like a click on the card.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from ..reflex import normalize

#: How long a spoken question waits for its answer. The approval itself lives 5 min (card), but a "ja"
#: minutes later most likely belongs to something else.
ANSWER_WINDOW_S = 60.0

_NO_WORDS = frozenset(
    {"nein", "nee", "ne", "noe", "nicht", "nichts", "kein", "keine", "keinen", "lass", "lassen", "abbrechen",
     "stopp", "stop", "halt", "niemals", "nie", "spaeter", "warte", "vergiss", "ablehnen", "abgelehnt", "no"}
)  # fmt: skip
_YES_WORDS = frozenset(
    {"ja", "jawohl", "jo", "jep", "jup", "yes", "klar", "genau", "gerne", "gern", "okay", "ok", "passt",
     "los", "sicher", "freigeben", "mach", "machen", "tu", "ordnung", "fall", "unbedingt", "bitteschoen"}
)  # fmt: skip
#: Words that may stand around a yes without changing it ("ja, mach das bitte").
_FILLER = frozenset(
    {"sir", "bitte", "danke", "das", "es", "doch", "mal", "ruhig", "na", "einfach", "schon", "dann", "und",
     "auf", "jeden", "in", "aehm", "aeh", "hm", "gut", "sehr", "gerade", "jetzt", "sofort", "go", "ace"}
)  # fmt: skip


_CLEAR_NO = frozenset({"nein", "nee", "noe", "no", "abbrechen", "ablehnen", "abgelehnt"})


def parse(text: str) -> str | None:
    """``"approved"``, ``"denied"`` or ``None`` (not an answer to the question)."""
    words = normalize(text).split()
    if not words:
        return None
    if len(words) > 8:
        # a long sentence is an answer only when it OPENS with a clear no — „nein, auf keinen Fall …“ (28.12);
        # a new command that merely contains „nicht“ stays a command
        return "denied" if words[0] in _CLEAR_NO else None
    if any(word in _NO_WORDS for word in words):
        return "denied"
    if all(word in _YES_WORDS or word in _FILLER for word in words) and any(w in _YES_WORDS for w in words):
        return "approved"
    if words in (["freigabe", "erteilt"], ["freigabe", "ist", "erteilt"]) and not text.rstrip().endswith("?"):
        return "approved"
    return None


def is_grant(text: str) -> bool:
    """Noah's own approval phrase („Freigabe erteilt“), said as a statement."""
    words = normalize(text).split()
    return words in (["freigabe", "erteilt"], ["freigabe", "ist", "erteilt"]) and not text.rstrip().endswith(
        "?"
    )


NOTHING_TO_APPROVE = "Gerade wartet nichts auf eine Freigabe — sag mir einfach, was ich machen soll."

#: Longer than this cannot be read out faithfully — then Ace asks with the HUD card only.
MAX_SPOKEN = 160
MAX_POINTS = 4
_BOUND = re.compile(r"hwnd:\d+")


def _spoken_value(value: Any) -> str | None:
    """The value as Ace can say it COMPLETELY, "" for nothing to say, ``None`` = cannot be said faithfully
    (Codex review 2026-09-25: a question must never hide part of what the approval covers)."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    text = str(value).strip()
    if any(ord(char) < 32 or ord(char) == 127 for char in text) or _BOUND.fullmatch(text):
        return None
    if re.match(r"^https?://", text, re.I):
        parts = urlsplit(text)
        if parts.query or parts.fragment or parts.username or parts.password or not parts.netloc:
            return None
        text = parts.netloc.removeprefix("www.") + parts.path.rstrip("/")
    return None if len(text) > MAX_SPOKEN else text


def question(description: str, args: dict[str, Any]) -> str | None:
    """What Ace asks: the tool's own German one-liner plus the key arguments, read out (PLAN §12: "liest
    Kernpunkte vor"). ``description`` is the first docstring line of the tool, e.g. "Öffnet ein Programm
    oder eine Webseite (…)." → "Öffnet ein Programm oder eine Webseite: x.com. Soll ich das für dich tun?"
    """
    what = re.sub(r"\s*\([^)]*\)", "", description).split(":")[0].strip().rstrip(".") or "Das"
    title = args.get("title")
    speakable_title = isinstance(title, str) and bool(title.strip()) and bool(_spoken_value(title))
    spoken = [
        # the bound window is read by its title — only that field, only with a title that can be said
        "" if key == "window" and _BOUND.fullmatch(str(value)) and speakable_title else _spoken_value(value)
        for key, value in args.items()
    ]
    if len(args) > MAX_POINTS or any(value is None for value in spoken):
        return None  # cannot be said completely → the HUD card shows everything
    points = [value for value in spoken if value]
    head = f"{what}: {', '.join(points)}" if points else what
    return f"{head}. Soll ich das für dich tun?"
