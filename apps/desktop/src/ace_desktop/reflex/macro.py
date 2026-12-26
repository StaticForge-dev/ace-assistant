"""Economic calendar by voice or Telegram — understood without the LLM.

Understood (whole sentence, like the news questions):

* „Was steht heute an Wirtschaftsdaten an?" · „Wirtschaftskalender" · „Forex Factory"
* „Welche wichtigen US-Daten kommen morgen?" · „Makro-Termine diese Woche" · „Was kommt diese Woche an News?"
  (only with a clear economic word — „News" alone stays the news tool)
* „… alle …" / „auch die unwichtigen" → the window shows every impact level

A wrong guess is worse than handing the sentence to the brain: without one of the calendar words below,
nothing here matches.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

#: One of these must be in the sentence — the anchor that makes it a calendar question.
_TOPIC = re.compile(
    r"\b(?:wirtschafts?[-\s]?(?:daten|kalender|termine|zahlen|news)"
    r"|wirtschaftliche[nrs]?\s+(?:daten|termine|zahlen|kennzahlen)"
    r"|(?:inflations|arbeitsmarkt|konjunktur)[-\s]?(?:daten|zahlen)"
    r"|makro[-\s]?(?:daten|termine|kalender|radar)?"
    r"|forex\s*factory|high[-\s]?impact|konjunkturdaten|(?:us|usa|euro|eu)[-\s]?(?:daten|zahlen)"
    r"|zinsentscheid\w*|notenbank\w*|fed[-\s]?(?:termin|sitzung)\w*|ezb[-\s]?(?:termin|sitzung)\w*"
    r"|inflationsdaten|arbeitsmarktdaten|cpi|nfp|fomc)\b"
)
_TOMORROW = re.compile(r"\bmorgen\b")  # "übermorgen" has no word boundary before "morgen"
_DAY_AFTER = re.compile(r"\b(?:übermorgen|uebermorgen)\b")
#: "wann kommt CPI?" asks when the next one is — the answer names the days of the week (the whole feed)
_WEEK = re.compile(r"\b(?:woche|wochenkalender|die\s+naechsten\s+tage|die\s+nächsten\s+tage|wann)\b")
_ALL = re.compile(r"\balle\b|\bauch\s+(?:die\s+)?(?:unwichtigen|kleinen|weniger\s+wichtigen)\b")
#: Sentences that only mention the topic but want something else ("erinner mich an …" is a reminder,
#: handled before this) — a statement about trading is not a question for the calendar.
_NOT_A_QUESTION = re.compile(r"\b(?:kauf|verkauf|trade|order|long|short|position)\w*\b")


#: „Wie gut sind deine Makro-Prognosen?“ / „Zeig mir deine Trefferquote“ → Ace's own record (T+60)
_RECORD = re.compile(
    r"\b(?:wie\s+(?:gut|oft|genau)\s+(?:sind|waren|lagst|liegst|triffst)\s+(?:du|deine)\b.*"
    r"(?:prognose|vorhersage|makro|wirtschaftsdaten|termin)\w*"
    r"|(?:zeig\w*(?:\s+mir)?\s+)?(?:deine|die)\s+(?:makro[-\s]?)?trefferquote)"
)
#: „Zeig mir den Chart zum letzten Termin“ / „Wie hat Bitcoin auf die CPI-Daten reagiert?“ → T+0 chart
_REACTION = re.compile(
    r"\b(?:(?:chart|kurve|reaktion)\w*\s+(?:zum|vom|zu\s+den|auf\s+den|auf\s+die)\s+(?:letzten\s+)?"
    r"(?:termin|daten|zahlen|wirtschaftsdaten|makro\w*|cpi|nfp|fomc)"
    r"|wie\s+(?:hat|haben|ist)\s+(?:bitcoin|btc|ethereum|eth|der\s+markt|krypto)\s+(?:auf\s+)?.*reagiert)"
)


def parse(text: str) -> ToolCall | None:
    raw = " ".join((text or "").lower().split())
    if raw and _RECORD.search(raw):
        return ToolCall("macro.record", {})
    if raw and _REACTION.search(raw):
        from ace_core.macro_views import FAMILY_WORDS

        named = next((w for w in re.findall(r"[a-zäöü]+", raw) if w in FAMILY_WORDS), None)
        return ToolCall("macro.reaction", {"kind": named} if named else {})
    if not raw or not _TOPIC.search(raw) or _NOT_A_QUESTION.search(raw):
        return None
    if _WEEK.search(raw):
        which = "woche"
    elif _DAY_AFTER.search(raw):
        which = "uebermorgen"
    elif _TOMORROW.search(raw):
        which = "morgen"
    else:
        which = "heute"
    args: dict[str, object] = {"range": which}
    if _ALL.search(raw):
        args["alle"] = True
    return ToolCall("macro.calendar", args)
