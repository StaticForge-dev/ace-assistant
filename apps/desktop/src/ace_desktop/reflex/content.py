"""Content by voice or Telegram (M6d) — without the LLM.

Understood: „Schneid https://… auf 128 BPM, 8 Takte“ → ``content.beat_cut`` ·
„Mach aus https://… 3 Clips“ / „Schneid https://… in 5 Clips“ → ``content.make_clips`` ·
„Mach aus https://… 3 Clips, plane den besten heute 19 Uhr auf YouTube“ → ``social.clips_auto`` (PLAN §17) ·
„Mach GTA-Clips aus https://…“ / a ``twitch.tv/videos`` link → ``social.moments_auto`` ·
„Plane den neuesten Clip heute 19 Uhr auf YouTube“ → ``social.plan_clip`` (the best of the newest job) ·
„Zeig mir den Content“ / „Welche Clips sind fertig?“ / „Was ist geplant?“ → ``content.overview``.
Another clip: button „Posten: …“ in the Content window.
"""

from __future__ import annotations

import re

from ace_kernel.reminders import _AT, _DAY

from .fastpath import ToolCall

_URL = re.compile(r"https?://\S+", re.I)
_COUNT = re.compile(r"\b(\d{1,2}|ein|einen|zwei|drei|vier|fünf|fuenf|sechs|acht|zehn)\s+clips?\b", re.I)
_WORDS = {
    "ein": 1,
    "einen": 1,
    "zwei": 2,
    "drei": 3,
    "vier": 4,
    "fünf": 5,
    "fuenf": 5,
    "sechs": 6,
    "acht": 8,
    "zehn": 10,
}
_PLAN_BEST = re.compile(r"\bplan\w*\b.*\bbest\w*|\bbest\w*\b.*\bplan\w*", re.I)
_PLAN_CLIP = re.compile(r"\b(?:plane?n?|poste?n?)\b.*\b(?:neuest|letzt)\w*\s+clip\b", re.I)
_PLATFORM = re.compile(r"\b(youtube|instagram|insta|tiktok)\b", re.I)
_WHEN = re.compile(rf"\b{_DAY}?\s*(?:{_AT})?", re.I)
_MAKE = re.compile(r"\b(?:mach\w*|schneid\w*|erstell\w*|cut)\b", re.I)
_LOOK = re.compile(
    r"\b(?:zeig\w*|öffne\w*|oeffne\w*|welche|was)\b.*\b(?:content|clips?|posts?|geplant\w*)\b"
    r"|\b(?:content|clip)[-\s]?fenster\b",
    re.I,
)


_BEAT = re.compile(
    r"\b(?P<bpm>\d{2,3})\s*bpm\b.*?\b(?P<bars>\d{1,2})\s*(?:takte?n?)\b(?:.*?\b(?P<preset>smooth|hard|chaos)\b)?",
    re.I,
)


def _destination(args: dict[str, object], outside_link: str, after_link: str) -> None:
    """Platform, day and time from the sentence (a link's own words never choose them)."""
    if platform := _PLATFORM.search(outside_link):
        args["platform"] = {"insta": "instagram"}.get(platform.group(1).lower(), platform.group(1).lower())
    for m in _WHEN.finditer(after_link.lower()):
        if m["day"] and "day" not in args:
            args["day"] = " ".join(m["day"].split())
        hour, minute = m["hour"] or m["hour2"], m["minute"] or m["minute2"]
        if hour and "time" not in args:
            args["time"] = f"{int(hour):02d}:{int(minute or 0):02d}"


_MOMENTS = re.compile(r"\b(gta|highlights?|momente|ausraster|stream-?clips?)\b|twitch\.tv/videos/", re.I)


def parse(text: str) -> ToolCall | None:
    raw = " ".join((text or "").split())
    url = _URL.search(raw)
    beat = _BEAT.search(raw)
    if url and beat and _MAKE.search(raw):  # „Schneid <Link> auf 128 BPM, 8 Takte, hard“
        args: dict[str, object] = {
            "video": url.group(0).rstrip(".,!?"),
            "bpm": int(beat.group("bpm")),
            "bars": int(beat.group("bars")),
        }
        if beat.group("preset"):
            args["preset"] = beat.group("preset").lower()
        return ToolCall("content.beat_cut", args)
    if url and _MAKE.search(raw) and re.search(r"\bclips?\b", raw, re.I):
        count = _COUNT.search(raw)
        number = 3
        if count:
            word = count.group(1).lower()
            number = int(word) if word.isdigit() else _WORDS[word]
        found = list(_URL.finditer(raw))
        link = " ".join(m.group(0).rstrip(".,!?") for m in found)
        outside, after = _URL.sub(" ", raw), raw[found[-1].end() :]  # a link's own words never choose
        if _PLAN_BEST.search(raw):  # „… 3 Clips, plane den besten heute 19 Uhr auf YouTube“
            args = {"url": link, "count": max(1, min(number, 15))}
            _destination(args, outside, after)
            return ToolCall("social.clips_auto", args)
        if _MOMENTS.search(raw):
            args = {"url": link, "count": max(1, min(number if count else 10, 30))}
            if platform := _PLATFORM.search(outside):
                args["platform"] = {"insta": "instagram"}.get(
                    platform.group(1).lower(), platform.group(1).lower()
                )
            return ToolCall("social.moments_auto", args)  # cut + plan every clip of a listed creator
        return ToolCall("content.make_clips", {"url": link, "count": max(1, min(number, 15))})
    if not url and _PLAN_CLIP.search(raw):
        args = {}
        _destination(args, raw, raw)
        return ToolCall("social.plan_clip", args)
    from .brain import (
        parse as parse_brain,
    )  # its ideas sentences („Zeig mir die Clip-Ideen“) go to the backlog

    if not url and _LOOK.search(raw) and parse_brain(raw) is None:
        return ToolCall("content.overview", {})
    return None
