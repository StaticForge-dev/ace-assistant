"""News and briefings by voice or Telegram (M6a) — understood without the LLM, like reminders.

Understood (PLAN §17: „Was passiert gerade in Deutschland?" → Top 3 gesprochen + News-Fenster,
„zeig mir das" → Quelle im Browser, Stelle markiert):

* „Was gibt's Neues?" · „Was passiert gerade in Deutschland?" · „Nachrichten" · „Schlagzeilen"
* „Was gibt's Neues zu Bitcoin?" · „Nachrichten zu Gaza" (Thema wird wörtlich übernommen)
* „Zeig mir das" · „Zeig mir die Quelle" · „Zeig mir die zweite Meldung" · „Nummer drei" · „Mehr dazu"
* „Briefing" · „Brief mich" · „Gib mir mein Briefing"

Everything is anchored to the whole sentence: a stray „news" inside another sentence must not turn
into a news request — a wrong guess is worse than handing the sentence to the brain.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_LEAD = r"^(?:ace[,.]?\s+)?(?:hey\s+|hi\s+|hallo\s+)?(?:ace[,.]?\s+)?(?:bitte\s+)?"
#: Trailing politeness ("… bitte", "… mal") belongs to the sentence, not to the topic.
_END = r"(?:\s+(?:bitte|mal|jetzt|kurz|danke|denn))*\s*[?.!]*$"
#: "zeig mir mal", "sag mir bitte", "erzähl mir" — optional in front of every question.
_ASK = r"(?:(?:zeig|sag|erzaehl|erzähl|nenn|lies|gib)(?:e|st)?\s+(?:mir\s+)?(?:mal\s+)?(?:bitte\s+)?)?"
_WHERE = r"(?:\s+(?:in\s+(?:der\s+welt|deutschland|der\s+schweiz|österreich)|auf\s+der\s+welt|so))?"
_NOW = r"(?:\s+(?:gerade|heute|aktuell|jetzt|denn|so|sonst))*"

_TOPIC = r"(?:\s+(?:zu|zum|zur|über|ueber|wegen)\s+(?P<topic>.{2,60}?))?"

_NEWS_FORMS = (
    rf"was\s+gibt'?s(?:\s+es)?{_NOW}\s+neues",
    rf"was\s+gibt\s+es{_NOW}\s+neues",
    rf"gibt'?s(?:\s+es)?{_NOW}\s+(?:was|etwas)\s+neues",
    rf"gibt\s+es{_NOW}\s+(?:was|etwas)\s+neues",
    rf"was\s+(?:passiert|laeuft|läuft|geht|ist\s+los){_NOW}{_WHERE}",
    rf"was\s+ist{_NOW}\s+passiert",
    r"was\s+steht\s+(?:gerade\s+)?in\s+den\s+nachrichten",
    r"(?:die\s+)?(?:aktuellen\s+|neuesten\s+|wichtigsten\s+)?(?:nachrichten|schlagzeilen|news)",
    rf"neues{_WHERE}",
)
_NEWS = re.compile(_LEAD + _ASK + f"(?:{'|'.join(_NEWS_FORMS)})" + _TOPIC + _END)

#: "zeig mir das" — only with an object that can only mean the story Ace just named.
_ORDINALS = {
    "erste": 1, "ersten": 1, "erstes": 1, "eins": 1, "eine": 1,
    "zweite": 2, "zweiten": 2, "zweites": 2, "zwei": 2,
    "dritte": 3, "dritten": 3, "drittes": 3, "drei": 3,
    "vierte": 4, "vierten": 4, "vier": 4,
    "fuenfte": 5, "fünfte": 5, "fuenften": 5, "fünften": 5, "fuenf": 5, "fünf": 5,
}  # fmt: skip
_ORDINAL = "|".join(sorted(_ORDINALS, key=len, reverse=True))
_THING = r"(?:meldung|nachricht|artikel|quelle|story|seite|beitrag)"
_SHOW_FORMS = (
    rf"(?:das|die|den)\s+{_THING}",  # "zeig mir die Quelle"
    rf"(?:die|den|das)\s+(?P<ord>{_ORDINAL})(?:\s+{_THING})?",  # "zeig mir die zweite Meldung"
    rf"nummer\s+(?P<num>\d|{_ORDINAL})",
    r"(?:mehr|quelle|details?)\s+dazu",
    r"das(?:\s+(?:mal|bitte|genauer))?",  # "zeig mir das", "mach das auf"
)
#: The verb is required: a bare "das" must never be read as a command.
_SHOW = re.compile(
    _LEAD
    + r"(?:zeig|mach|oeffne|öffne|lies)(?:e|st)?\s+(?:mir\s+)?(?:mal\s+)?(?:bitte\s+)?"
    + f"(?:{'|'.join(_SHOW_FORMS)})"
    + r"(?:\s+(?:auf|an|zeigen|aufmachen|vor))?"
    + _END
)

_BRIEFING = re.compile(
    _LEAD
    + r"(?:(?:gib|mach|starte?)(?:e|st)?\s+(?:mir\s+)?(?:mal\s+)?(?:bitte\s+)?)?"
    + r"(?:(?:mein|das|ein)\s+)?(?:tages|morgen|abend)?[-\s]?briefing"
    + r"|"
    + _LEAD
    + r"brief\s+mich(?:\s+(?:mal|bitte|kurz))*"
    + _END
)


_WEEK = re.compile(
    _LEAD
    + r"(?:was\s+ist\s+heute\s+dran|was\s+steht\s+(?:heute\s+)?laut\s+(?:wochen)?plan\s+an"
    + r"|(?:zeig|sag)\s+(?:mir\s+)?(?:den\s+)?wochenplan|wochenplan)"
    + _END
)


def _clean_topic(topic: str | None) -> str:
    return re.sub(r"\s+", " ", (topic or "").strip().rstrip("?.!,")).strip()


def parse(text: str) -> ToolCall | None:
    """Sentence → ``news.top`` / ``news.show`` / ``briefing.now``; ``None`` = not a news sentence."""
    raw = " ".join((text or "").lower().split())
    if not raw:
        return None
    if _BRIEFING.match(raw):
        return ToolCall("briefing.now", {})
    if _WEEK.match(raw):
        return ToolCall("calendar.week", {})
    if m := _SHOW.match(raw):
        spoken = m.groupdict().get("ord") or m.groupdict().get("num")
        which = int(spoken) if (spoken or "").isdigit() else _ORDINALS.get(spoken or "", 1)
        return ToolCall("news.show", {"which": which})
    if m := _NEWS.match(raw):
        topic = _clean_topic(m.groupdict().get("topic"))
        return ToolCall("news.top", {"topic": topic} if topic else {})
    return None
