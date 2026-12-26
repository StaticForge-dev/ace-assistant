"""The AI-video studio by voice or Telegram (M6i) — whole sentences only.

„Mach aus dem Trend von heute ein AI-Video“ / „Mach ein AI-Video aus dem Trend“ → ``studio.video``;
„Mach mir ein KI-Video / realistisches Video über …“ → ``studio.video`` with the wish (price card first).
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_LEAD = re.compile(r"^(?:ace|sir)[,!]?\s+", re.I)
_VIDEO = re.compile(
    r"^(?:mach\w*|erstell\w*)\s+(?:mir\s+)?(?:aus\s+dem\s+(?:neuesten\s+)?trend(?:\s+von\s+heute)?\s+ein\s+"
    r"(?:ai|ki)[-\s]?video|ein\s+(?:ai|ki)[-\s]?video\s+aus\s+dem\s+(?:neuesten\s+)?trend(?:\s+von\s+heute)?)$",
    re.I,
)


_REAL = re.compile(
    r"^(?:mach\w*|erstell\w*|generier\w*)\s+(?:mir\s+)?(?:ein(?:en)?\s+)?(?:kurz\w*\s+)?"
    r"(?:(?:ai|ki)[-\s]?video|realistisch\w*\s+(?:ki[-\s]?|ai[-\s]?)?video)\s+"
    r"(?:über|ueber|zu|von|zum\s+thema)\s+(?P<wish>\S.{0,400})$",  # „über Öl“ is a subject too (Codex)
    re.I,
)


_IMAGE = re.compile(
    r"^(?:mach\w*|erstell\w*|generier\w*|mal\w*)\s+(?:mir\s+)?(?:ein(?:e)?\s+)?(?:ki[-\s]?|ai[-\s]?)?"
    r"(?:bild|foto|grafik)\s+(?:von|mit|zu|über|ueber)\s+(?P<wish>\S.{2,400})$",
    re.I,
)


_SHORT = re.compile(
    r"^(?:mach\w*|erstell\w*|generier\w*|bau\w*)\s+(?:mir\s+)?(?:ein(?:en)?\s+)?(?:kurz\w*\s+)?"
    r"(?:video|clip|short)\s+(?:über|ueber|zu|von|zum\s+thema)\s+(?P<wish>\S.{2,300})$",
    re.I,
)


def parse(text: str) -> ToolCall | None:
    raw = _LEAD.sub("", " ".join((text or "").split()).strip(" .!?"))
    if _VIDEO.match(raw):
        return ToolCall("studio.video", {})
    if match := _REAL.match(raw):
        return ToolCall("studio.video", {"wish": match.group("wish").strip()})
    if match := _IMAGE.match(raw):
        return ToolCall("studio.image", {"wish": match.group("wish").strip()})
    if match := _SHORT.match(raw):
        return ToolCall("studio.short_video", {"wish": match.group("wish").strip()})
    return None
