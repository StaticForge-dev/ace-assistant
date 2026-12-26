"""Ace's agents by voice or Telegram — whole sentences, no LLM (PLAN §8: „Abbruch per Klick/Stimme“).

„Zeig mir die Agenten“ / „Was machen die Agenten?“ → ``agents.show`` · „Pausier den Trader“ / „Trader
pausieren“ → ``agents.pause`` · „Setz den Trader fort“ / „Trader fortsetzen“ → ``agents.resume`` ·
„Brich den Operator ab“ / „Operator abbrechen“ → ``agents.cancel`` (what it is doing now).
Only a sentence that names exactly ONE known agent is taken — „Pausiere Spotify“ stays a media command.
"""

from __future__ import annotations

import re
from functools import lru_cache

from ..agents import Profile, find_agent, load_profiles
from .fastpath import ToolCall

_ACE = r"^\s*(?:ace\s*[,:]?\s+)?"
_SHOW = re.compile(
    _ACE + r"(?:zeig\w*(?:\s+mir)?\s+(?:die\s+|meine\s+)?agenten|was\s+machen\s+(?:die\s+|meine\s+)?agenten"
    r"|agenten\s+zeigen)\s*[?.!]*\s*$",
    re.I,
)
_PAUSE = re.compile(
    _ACE + r"(?:pausier(?:e|en)?\s+(?P<a>.+?)|(?P<b>.+?)\s+pausieren|halt\w*\s+(?P<c>.+?)\s+an)\s*[.!]*\s*$",
    re.I,
)
_ACTIVITY = re.compile(
    _ACE + r"(?:zeig\w*(?:\s+mir)?\s+(?:die\s+)?(?:live[- ]?)?aktivit(?:ä|ae)t|was\s+machst\s+du\s+gerade"
    r"|was\s+hast\s+du\s+(?:gerade|eben|zuletzt)\s+gemacht)\s*[?.!]*\s*$",
    re.I,
)
_REVIEW = re.compile(
    _ACE + r"(?:(?:zeig\w*(?:\s+mir)?\s+)?(?:den\s+)?(?:wochen)?r(?:ü|ue)ckblick"
    r"|was\s+hast\s+du\s+diese\s+woche\s+(?:alles\s+)?gemacht)\s*[?.!]*\s*$",
    re.I,
)
_CANCEL = re.compile(
    _ACE + r"(?:brich\s+(?P<a>.+?)\s+ab|(?P<b>.+?)\s+abbrechen|stoppe?\s+(?P<c>.+?)\s+jetzt)\s*[.!]*\s*$",
    re.I,
)
_RESUME = re.compile(
    _ACE
    + r"(?:setz\w*\s+(?P<a>.+?)\s+fort|(?P<b>.+?)\s+fortsetzen|lass\s+(?P<c>.+?)\s+weiter\w*)\s*[.!]*\s*$",
    re.I,
)


@lru_cache(maxsize=1)
def _profiles() -> tuple[Profile, ...]:
    from ..paths import repo_root

    good, _broken = load_profiles(repo_root() / "config" / "agents")
    return tuple(good)


def parse(text: str, profiles: tuple[Profile, ...] | None = None) -> ToolCall | None:
    raw = (text or "").strip()
    if _SHOW.match(raw):
        return ToolCall("agents.show", {})
    if _ACTIVITY.match(raw):
        return ToolCall("ui.activity", {})
    if _REVIEW.match(raw):
        return ToolCall("ui.review", {})
    for pattern, tool in ((_CANCEL, "agents.cancel"), (_PAUSE, "agents.pause"), (_RESUME, "agents.resume")):
        if m := pattern.match(raw):
            who = next(g for g in (m["a"], m["b"], m["c"]) if g)
            agent = find_agent(list(_profiles() if profiles is None else profiles), who)
            if agent is not None:
                return ToolCall(tool, {"agent": agent.name})
    return None
