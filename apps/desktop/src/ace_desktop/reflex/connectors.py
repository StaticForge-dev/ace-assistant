"""Connector hub by voice or Telegram (M6i) — without the LLM, whole sentences only.

„Zeig mir die Konnektoren“ → ``connectors.status`` · „Such in Google Drive nach dem Angebot Müller“ /
„Schau in Gamma nach meinen Präsentationen“ / „Schau im Shop nach den Bestellungen von heute“ →
``connector.ask`` (read tools only — shop changes stay with Ace's own guarded Admin API) ·
„Mach mir eine Playlist mit Lofi“ → ``connector.playlist`` · „Leg C:\\Notizen\\plan.txt in Drive ab“ →
``connector.drive_save`` · „Mach den Wochen-Review als Präsentation“ → ``connector.review_deck``.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_LEAD = re.compile(r"^(?:ace|sir)[,!]?\s+", re.I)
_STATUS = re.compile(
    r"^(?:zeig\w*|öffne\w*|oeffne\w*)(?:\s+mir)?\s+(?:die\s+)?(?:konnektoren|connectors?)(?:[-\s]?fenster)?$",
    re.I,
)
_NAMES = {"google drive": "Google Drive", "drive": "Google Drive", "gamma": "Gamma", "lovable": "Lovable",
          "higgsfield": "Higgsfield", "spotify": "Spotify", "shopify": "Shopify",
          "shop": "Shopify"}  # fmt: skip
_ASK = re.compile(
    r"^(?:such\w*|schau\w*|guck\w*|lies)\s+(?:mal\s+)?(?:in|im)\s+"
    r"(?P<name>google\s+drive|drive|gamma|lovable|higgsfield|spotify|shopify|shop)\s+nach\s+(?P<task>.{2,300})$",
    re.I,
)
_PLAYLIST = re.compile(
    r"^(?:mach|erstell|bau)\w*(?:\s+mir)?\s+(?:eine\s+)?(?:spotify[-\s]?)?playlist\s*(?:mit|aus|für|:)?\s*"
    r"(?P<wish>\S.{1,200})$",
    re.I,
)
_DRIVE = re.compile(
    r"^(?:speicher\w*|leg\w*|lad\w*)\s+(?P<path>[a-z]:\\.+?)\s+(?:in|nach|auf)\s+(?:google\s+)?drive"
    r"(?:\s+(?:ab|hoch))?$",
    re.I,
)
_DECK = re.compile(
    r"^(?:mach|erstell|bau)\w*(?:\s+mir)?\s+(?:den\s+|einen\s+)?wochen[-\s]?(?:review|rückblick|rueckblick)"
    r"\s+als\s+(?:präsentation|praesentation|deck|gamma)$",
    re.I,
)


def parse(text: str) -> ToolCall | None:
    raw = _LEAD.sub("", " ".join((text or "").split()).strip(" .!?"))
    if _STATUS.match(raw):
        return ToolCall("connectors.status", {})
    if match := _ASK.match(raw):
        name = _NAMES[" ".join(match.group("name").lower().split())]
        return ToolCall("connector.ask", {"connector": name, "task": match.group("task").strip()})
    if match := _PLAYLIST.match(raw):
        return ToolCall("connector.playlist", {"wish": match.group("wish").strip()})
    if match := _DRIVE.match(raw):
        return ToolCall("connector.drive_save", {"path": match.group("path").strip()})
    if _DECK.match(raw):
        return ToolCall("connector.review_deck", {})
    return None
