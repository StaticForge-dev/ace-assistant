"""Revenue and video numbers by voice or Telegram (M6e) — without the LLM.

„Was habe ich diese Woche eingenommen?“ / „Zeig mir den Umsatz“ → ``analytics.revenue`` (7 or 30 days) ·
„Welche Videos laufen gerade?“ / „Zeig mir die Video-Statistik“ → ``analytics.videos`` ·
„Einnahme 50 Euro Content“ / „Trag 120 € Website ein“ → ``revenue.add`` ·
„Wie viel Zeit habe ich diese Woche gesteckt?“ / „Zeig mir den Zeitaufwand“ → ``analytics.time`` ·
„Trag 2 Stunden Trading ein“ / „Ich habe 90 Minuten Content gemacht“ / „Ich hab 2 Stunden getradet“ →
``analytics.add_time``.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_LEAD = re.compile(r"^(?:ace|sir)[,!]?\s+", re.I)
_PERIOD = (
    r"(?:\s+(?P<period>heute|diese\s+woche|der\s+woche|diesen\s+monat|im\s+monat|vom\s+monat"
    r"|letzte\s+30\s+tage))?"
)
#: complete sentences only — "Öffne die Datei Umsatz.xlsx" is not a question about revenue (Codex review M6e)
_REVENUE = (
    re.compile(rf"^(?:was|wie\s*viel)\s+habe\s+ich{_PERIOD}\s+(?:eingenommen|verdient|umgesetzt)$", re.I),
    re.compile(
        rf"^(?:zeig\w*|öffne\w*|oeffne\w*)(?:\s+mir)?\s+(?:den\s+|die\s+)?(?:umsatz|einnahmen)"
        rf"(?:[-\s]?fenster)?{_PERIOD}$",
        re.I,
    ),
)
_VIDEOS = re.compile(
    r"^(?:welche\s+videos?\s+laufen(?:\s+gerade)?|wie\s+laufen\s+(?:meine\s+)?videos?(?:\s+gerade)?"
    r"|(?:zeig\w*|öffne\w*|oeffne\w*)(?:\s+mir)?\s+(?:die\s+)?video[-\s]?(?:statistik|zahlen|analytics))$",
    re.I,
)
#: „Zeig mir die Instagram-Kommentare“ / „Gibt es neue Kommentare auf Instagram?“ → the HUD window only
_IG_COMMENTS = re.compile(
    r"^(?:(?:zeig\w*|öffne\w*|oeffne\w*)(?:\s+mir)?\s+(?:die\s+)?(?:neuen?\s+)?instagram[-\s]?kommentare"
    r"|gibt\s+es\s+neue\s+kommentare\s+(?:auf|bei)\s+instagram)$",
    re.I,
)
_ADD = re.compile(
    r"^(?:einnahme|trag\w*)\s+(?P<amount>\d+(?:[.,]\d{1,2})?)\s*(?:€|euro)\s*"
    r"(?P<source>content|website|websites|shop|sonstiges)?(?:\s+ein)?$",
    re.I,
)
_AMOUNT = r"(?P<n>\d{1,3}(?:[.,]\d{1,2})?)\s*(?P<unit>stunden?|std|h|minuten|min)"
_AREA = r"(?P<area>trading|content|business)"
_TIME_ADD = (
    re.compile(rf"^(?:trag\w*|zeit)\s+{_AMOUNT}\s+{_AREA}(?:\s+ein)?$", re.I),
    re.compile(
        rf"^ich\s+hab(?:e)?\s+(?:heute\s+)?{_AMOUNT}\s+(?:an\s+|f(?:ü|ue)r\s+)?(?:dem\s+|den\s+)?{_AREA}"
        r"\s+(?:gearbeitet|gemacht)$",
        re.I,
    ),
    re.compile(rf"^ich\s+hab(?:e)?\s+(?:heute\s+)?{_AMOUNT}\s+(?P<traded>getradet)$", re.I),
)
_TIME_SHOW = (
    re.compile(
        rf"^wie\s*viel\s+zeit\s+hab(?:e)?\s+ich{_PERIOD}\s+(?:in\s+(?:trading|content|business)\s+)?"
        r"(?:gesteckt|verbracht|gearbeitet|investiert)$",
        re.I,
    ),
    re.compile(
        rf"^(?:zeig\w*|öffne\w*|oeffne\w*)(?:\s+mir)?\s+(?:den\s+|die\s+)?(?:zeitaufwand|arbeitszeit)"
        rf"(?:[-\s]?fenster)?{_PERIOD}$",
        re.I,
    ),
)
#: calendar periods (this week = since Monday, this month = since the 1st) vs. one rolling window
_PERIODS = {
    "heute": {"period": "today"},
    "diese woche": {"period": "week"},
    "der woche": {"period": "week"},
    "diesen monat": {"period": "month"},
    "im monat": {"period": "month"},
    "vom monat": {"period": "month"},
    "letzte 30 tage": {"days": 30},
}


def parse(text: str) -> ToolCall | None:
    raw = _LEAD.sub("", " ".join((text or "").split()).strip(" .!?"))
    if match := _ADD.match(raw):
        said = (match.group("source") or "sonstiges").lower()
        source = {"websites": "website"}.get(said, said)
        return ToolCall("revenue.add", {"amount": match.group("amount").replace(",", "."), "source": source})
    if match := next((m for pattern in _TIME_ADD if (m := pattern.match(raw))), None):
        unit = "stunden" if match.group("unit").lower().startswith(("h", "s")) else "minuten"
        area = "trading" if "traded" in match.groupdict() and match.group("traded") else match.group("area")
        args = {"amount": match.group("n").replace(",", "."), "unit": unit, "area": area.lower()}
        return ToolCall("analytics.add_time", args)
    if match := next((m for pattern in _TIME_SHOW if (m := pattern.match(raw))), None):
        said = match.group("period")
        args = _PERIODS[" ".join(said.lower().split())] if said else {"days": 7}
        return ToolCall("analytics.time", dict(args))
    if _VIDEOS.match(raw):
        return ToolCall("analytics.videos", {})
    if _IG_COMMENTS.match(raw):
        return ToolCall("analytics.ig_comments", {})
    if match := next((m for pattern in _REVENUE if (m := pattern.match(raw))), None):
        said = match.group("period")
        args = _PERIODS[" ".join(said.lower().split())] if said else {"days": 7}  # no period: last 7 days
        return ToolCall("analytics.revenue", dict(args))
    return None
