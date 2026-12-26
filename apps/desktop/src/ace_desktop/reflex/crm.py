"""The small CRM by voice or Telegram — whole sentences, no LLM (lead data never reaches the free brain).

„Neuer Lead: Friseur Müller, will eine Website“ → ``crm.add`` (name up to the first comma, the rest a note) ·
„Lead Friseur Müller ist gewonnen für 800 Euro“ / „Setz den Lead Müller auf Angebot“ → ``crm.move`` ·
„Zeig mir die Leads“ / „Zeig mir das CRM“ / „Welche Leads habe ich?“ → ``crm.show_window`` ·
„Bau eine Demo-Website für Friseur Müller“ → ``crm.build_demo`` ·
„Recherchiere Leads: Friseure in Köln ohne Website“ → ``crm.research_leads`` (suggestions only).
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_ACE = r"^\s*(?:ace\s*[,:]?\s+)?"
_END = r"\s*[.!?]*\s*$"
_STAGE = (
    r"(?P<stage>neu|kontaktiert|angeschrieben|angerufen|demo|in\s+der\s+demo|angebot|im\s+angebot"
    r"|gewonnen|verloren|abgesagt)"
)
_AMOUNT = (
    r"(?:\s+(?:für|fuer|mit|über|ueber)\s+"
    r"(?P<amount>\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:[.,]\d{1,2})?)\s*(?:€|euro))?"
)
_ADD = re.compile(
    _ACE
    + r"(?:neuer|neuen)\s+(?:lead|website[-\s]?kunden?|interessenten?)\s*(?:[:,]\s*|\s+)(?P<rest>.{2,400}?)"
    + _END,
    re.I | re.S,
)
_MOVE = (
    re.compile(
        _ACE
        + r"(?:der\s+)?lead\s+(?P<name>.{2,120}?)\s+(?:ist|steht)\s+(?:jetzt\s+)?(?:auf\s+)?"
        + _STAGE
        + _AMOUNT
        + _END,
        re.I,
    ),
    re.compile(
        _ACE
        + r"(?:setz\w*|schieb\w*|stell\w*)\s+(?:den\s+)?lead\s+(?P<name>.{2,120}?)\s+(?:auf|in|nach)\s+"
        + _STAGE
        + _AMOUNT
        + _END,
        re.I,
    ),
)
_SHOW = re.compile(
    _ACE + r"(?:zeig\w*(?:\s+mir)?\s+(?:die\s+|meine\s+|das\s+)?(?:leads|crm|website[-\s]?kunden)"
    r"|welche\s+leads\s+(?:habe\s+ich|gibt\s+es|sind\s+offen)|wie\s+(?:stehen|laufen)\s+(?:meine\s+|die\s+)?leads)"
    + _END,
    re.I,
)
_DEMO = re.compile(
    _ACE
    + r"(?:bau\w*|mach\w*|erstell\w*)\s+(?:mir\s+)?(?:eine?\s+)?demo[-\s]?(?:website|webseite|seite|site)"
    r"\s+f(?:ü|ue)r\s+(?:den\s+lead\s+)?(?P<name>.{2,120}?)" + _END,
    re.I,
)
#: „Recherchiere Leads: Friseure in Köln“ / „Such mir Leads für Restaurants in Bonn“ (PLAN §8 Lead-Recherche)
_RESEARCH = re.compile(
    _ACE + r"(?:recherchier\w*|such\w*|find\w*)\s+(?:mir\s+)?(?:neue\s+)?(?:leads|website[-\s]?kunden|kunden)"
    r"\s*(?:[:,]\s*|\s+(?:für|fuer|unter|bei)\s+)(?P<target>.{3,200}?)" + _END,
    re.I,
)
_STAGES = {
    "angeschrieben": "kontaktiert",
    "angerufen": "kontaktiert",
    "in der demo": "demo",
    "im angebot": "angebot",
    "abgesagt": "verloren",
}


_AND_DEMO = re.compile(
    r"\s*(?:,|\bund\b)\s*(?:dann\s+|bitte\s+)?(?:bau\w*|mach\w*|erstell\w*)\s+(?:ihm|ihr|ihnen|denen|mir)?\s*"
    r"(?:bitte\s+)?(?:gleich\s+)?(?:eine?\s+)?demo[-\s]?(?:website|webseite|seite|site)\b[^,]*",
    re.I,
)


def parse_all(text: str) -> tuple[ToolCall, ...] | None:
    """Like ``parse``, but a new lead with „…, bau eine Demo-Website“ gives BOTH calls, in order."""
    raw = (text or "").strip()
    if _ADD.match(raw) and (demo := _AND_DEMO.search(raw)):
        lead = parse(raw[: demo.start()] + raw[demo.end() :])
        if lead is not None and lead.tool == "crm.add":
            return (lead, ToolCall("crm.build_demo", {"lead": lead.args["name"]}))
    call = parse(raw)
    return (call,) if call is not None else None


def parse(text: str) -> ToolCall | None:
    raw = (text or "").strip()
    if _SHOW.match(raw):
        return ToolCall("crm.show_window", {})
    if m := _DEMO.match(raw):
        return ToolCall("crm.build_demo", {"lead": m.group("name").strip(" ,")})
    if m := _RESEARCH.match(raw):
        return ToolCall("crm.research_leads", {"target": m.group("target").strip(" ,")})
    for pattern in _MOVE:
        if m := pattern.match(raw):
            said = " ".join(m.group("stage").lower().split())
            args = {"lead": m.group("name").strip(" ,"), "stage": _STAGES.get(said, said)}
            if m.group("amount"):
                args["amount"] = m.group("amount")
            return ToolCall("crm.move", args)
    if m := _ADD.match(raw):
        name, _, note = m.group("rest").partition(",")
        name = name.strip(" .")
        if len(name) < 2:
            return None
        args = {"name": name}
        if note.strip(" ."):
            args["note"] = note.strip(" .")
        return ToolCall("crm.add", args)
    return None
