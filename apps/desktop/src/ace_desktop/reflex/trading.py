"""Paper trading by voice or Telegram (M6g) — whole sentences only, no LLM.

„Paper Long BTC Stop 61000 Ziel 64000“ / „Paper-Long ETH, Stop 2.600, Ziel 2.900“ → ``trading.paper_open`` ·
„Schließ den Paper-Trade BTC“ → ``trading.paper_close`` · „Zeig mir das Trading“ / „Wie laufen die Setups?“ →
``trading.show_window`` · „Teste die Setups neu“ / „Mach den Backtest“ → ``trading.backtest`` ·
„Zeichne das Vortageshoch und -tief“ → ``pine.mark_yesterday`` ·
„Zeichne Long Einstieg 100 Stop 90 Ziel 120“ → ``pine.mark_trade``.
"""

from __future__ import annotations

import re

from ace_core.trading import MARKET_NAMES

from .fastpath import ToolCall

_LEAD = re.compile(r"^(?:ace|sir)[,!]?\s+", re.I)
_NUM = r"\d{1,3}(?:[.\s]\d{3})*(?:,\d+)?|\d+(?:[.,]\d+)?"
_MARKET = "|".join(
    re.escape(name.lower()).replace(r"\ ", r"\s+") for name in sorted(MARKET_NAMES, key=len, reverse=True)
)
_OPEN = re.compile(
    rf"^paper[-\s]?(?P<side>long|short)\s+(?P<market>{_MARKET}),?\s+stop\s+(?P<stop>{_NUM})"
    rf"(?:,?\s+(?:ziel|target|tp)\s+(?P<target>{_NUM}))?$",
    re.I,
)
_CLOSE = re.compile(rf"^(?:schlie(?:ß|ss)\w*)\s+(?:den\s+)?paper[-\s]?trade\s+(?P<market>{_MARKET})$", re.I)
_SHOW = re.compile(
    r"^(?:zeig\w*|öffne\w*|oeffne\w*)(?:\s+mir)?\s+(?:das\s+)?(?:paper[-\s]?)?trading(?:[-\s]?fenster)?$",
    re.I,
)

_STATUS = re.compile(
    r"^(?:ist|sind)\s+(?:gerade\s+|jetzt\s+|noch\s+|aktuell\s+|irgendwo\s+)*(?:ein|irgendein|einer|welche)?"
    r"\s*(?:paper[-\s]?)?(?:trades?|positionen?)\s+(?:gerade\s+|noch\s+|jetzt\s+)*offen"
    r"|^(?:hast\s+du|haben\s+wir|habe\s+ich|hab\s+ich|gibt\s+es|laufen?)\s+(?:gerade\s+|jetzt\s+|noch\s+|aktuell\s+)*"
    r"(?:einen\s+|irgendwelche\s+)?(?:offenen?|laufenden?)?\s*(?:paper[-\s]?)?(?:trades?|positionen?)(?:\s+offen)?"
    r"|^(?:wie\s+(?:läuft|laeuft|steht)|was\s+macht)\s+(?:das|der|mein|dein|unser)?\s*(?:trading(?!view)|trader)"
    r"(?:[-\s]?agent)?(?:\s+(?:gerade|so|heute))?"
    r"|^trading[-\s]?(?:status|stand|agent)"
    r"|^(?:kannst\s+du\s+|könntest\s+du\s+|koenntest\s+du\s+)?(?:mal\s+)?(?:nach)?(?:schau|guck|prüf|pruef|check)\w*"
    r"\b.*\b(?:trades?|trader|trading|positionen?)\b"
    r"|^(?:zeig\w*(?:\s+mir)?|wo\s+(?:sind|finde\s+ich))\s+(?:die\s+)?(?:logs?\s+(?:des|vom)\s+)?trading[-\s]?"
    r"(?:agent[-\s]?)?(?:logs?)?$",
    re.I,
)
_QUESTION = re.compile(
    r"^(?:wie|was|wo|ist|sind|gibt|gab|hast|habe|hab|haben|kannst|koenntest|könntest|laeuft|läuft|laufen"
    r"|steht|stehen|sag|erzaehl|erzähl)\b",
    re.I,
)
_TRADING_WORD = re.compile(r"\b(?:trades?|trader|trading|positionen?)\b", re.I)
_KNOWLEDGE = re.compile(
    r"\b(?:brain|gehirn|gedächtnis|gedaechtnis|vault|notiz\w*|wiki|obsidian|weißt\s+du|weisst\s+du)\b"
    r"|^was\s+(?:ist|sind)\s+(?:ein|eine|einer)\b|^was\s+(?:bedeutet|heißt|heisst)\b|^wie\s+funktionier\w*",
    re.I,
)
_SPECIFIC = re.compile(
    r"\b(?:warum|wieso|weshalb|wann|sicher|genau|wie\s+viele?|welche[rsnm]?|verlor\w*|verlust\w*"
    r"|gewonn\w*|gewinn\w*|minus|plus|erklär\w*|erklaer\w*|gestern|letzte[nrsm]?|arena|claude|cloud)\b",
    re.I,
)
_SETUPS = re.compile(
    r"^(?:wie\s+(?:laufen|stehen)\s+(?:die\s+)?setups|zeig\w*(?:\s+mir)?\s+(?:das\s+)?playbook)$", re.I
)
_BACKTEST = re.compile(
    r"^(?:teste?|prüf\w*|pruef\w*)\s+(?:die\s+)?setups(?:\s+neu)?$|^(?:mach|starte?)\s+(?:den\s+)?backtest(?:\s+neu)?$",
    re.I,
)
_RESEARCH = re.compile(
    r"^(?:such\w*|find\w*)(?:\s+(?:mir|nach))?\s+neuen?\s+(?:trading[-\s]?)?(?:setups?|regeln?)$"
    r"|^starte?\s+(?:den\s+)?setup[-\s]?forscher$",
    re.I,
)
_DRAW = r"(?:zeichn\w*|markier\w*)(?:\s+mir)?\s+"
_PINE_DAY = re.compile(
    rf"^{_DRAW}(?:(?:das|die|den)\s+)?(?:vortag(?:es)?(?:hoch(?:\s+und\s+-?(?:vortages)?tief)?)?"
    r"|(?:gestern\s+|gestriges\s+)?hoch\s+und\s+tief(?:\s+von\s+gestern)?)$",
    re.I,
)
_PINE_TRADE = re.compile(
    rf"^{_DRAW}(?:(?:die|eine)\s+)?(?:(?P<side>long|short),?\s+)?(?:trade[-\s]?idee,?\s+)?einstieg\s+(?P<entry>{_NUM}),?\s+"
    rf"stop\s+(?P<stop>{_NUM}),?\s+(?:ziel|target|tp)\s+(?P<target>{_NUM})$",
    re.I,
)


def _number(text: str) -> str:
    """German or plain: „61.000“ → 61000, „2.600,5“ → 2600.5, „61000.5“ → 61000.5."""
    text = text.replace(" ", "")
    if "," in text:
        return text.replace(".", "").replace(",", ".")
    if re.fullmatch(r"[1-9]\d{0,2}(?:\.\d{3})+", text):  # „0.080“ is a small price, never 80
        return text.replace(".", "")
    return text


def parse(text: str) -> ToolCall | None:
    raw = _LEAD.sub("", " ".join((text or "").split()).strip(" .!?"))
    if match := _OPEN.match(raw):
        args = {
            "market": match.group("market").upper(),
            "side": match.group("side").lower(),
            "stop": _number(match.group("stop")),
        }
        if match.group("target"):
            args["target"] = _number(match.group("target"))
        return ToolCall("trading.paper_open", args)
    if match := _CLOSE.match(raw):
        return ToolCall("trading.paper_close", {"market": match.group("market").upper()})
    knowledge = bool(_KNOWLEDGE.search(raw)) or bool(_SPECIFIC.search(raw))
    if _STATUS.match(raw) and not knowledge:
        return ToolCall("trading.status", {})
    if _SHOW.match(raw) or _SETUPS.match(raw):
        return ToolCall("trading.show_window", {})
    if _BACKTEST.match(raw):
        return ToolCall("trading.backtest", {})
    if _RESEARCH.match(raw):
        return ToolCall("trading.research_setups", {})
    if _QUESTION.match(raw) and _TRADING_WORD.search(raw) and not knowledge:
        return ToolCall("trading.status", {})
    if _PINE_DAY.match(raw):
        return ToolCall("pine.mark_yesterday", {})
    if match := _PINE_TRADE.match(raw):
        args = {name: _number(match.group(name)) for name in ("entry", "stop", "target")}
        if match.group("side"):
            args["side"] = match.group("side").lower()
        return ToolCall("pine.mark_trade", args)
    return None
