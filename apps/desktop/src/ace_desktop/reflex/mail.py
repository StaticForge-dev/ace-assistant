"""Mail questions by voice or Telegram (M6b) — understood without the LLM, so mail never reaches it.

Understood: „Hab ich neue Mails?“ · „Zeig mir das Postfach“ · „Was ist im Posteingang?“ · „E-Mails checken“ ·
„Wie viele Mails warten?“ → ``mail.inbox`` (the mail window + counts). Writing, sending, answering or deleting
mail is NOT matched here: those sentences are no question about the inbox.
"""

from __future__ import annotations

import re

from .fastpath import ToolCall

_TOPIC = re.compile(r"\b(?:e[-\s]?mails?|mails?|postfach|posteingang|inbox)\b")
_ASK = re.compile(
    r"\b(?:hab\w*|gibt|neue[ns]?|zeig\w*|oeffne\w*|öffne\w*|was|wie\s*viele|check\w*|pruef\w*|prüf\w*"
    r"|schau\w*|warte\w*|liegt|liegen|ungelesen\w*)\b"
)
_NOT = re.compile(r"\b(?:schreib\w*|schick\w*|send\w*|beantwort\w*|loesch\w*|lösch\w*|weiterleit\w*)\b")


#: one sender: an address, a domain, or a name of 1–3 words (shortest first: "Klaus ab jetzt" → "Klaus")
_W = (
    r"(?P<who>[\w.+-]+@[\w-]+(?:\.[\w-]+)+|@?[\w-]+(?:\.[\w-]+)*\.[a-z]{2,24}"
    r"|[^\W\d_][\w-]*(?: [^\W\d_][\w-]*){0,2}?)"
)
_NOW = r"(?:(?:ab )?jetzt )?(?:ab sofort )?(?:immer )?"
_MAILS = r"(?:e-?mails|mails|nachrichten)"
_SELF = r"(?:automatisch|selbst|selber|eigenständig|alleine?)"
_ASKING = r"(?:erst|vorher|zuerst) (?:nach)?fragen(?:,? bevor du (?:antwortest|sie beantwortest))?"
_FORMS: tuple[tuple[str, str], ...] = (
    ("auto", rf"(?:für|bei|an) {_W} {_NOW}{_SELF} (?:antworten|beantworten)"),
    ("auto", rf"(?:antworte|beantworte) (?:(?:den )?{_MAILS} von )?{_W} {_NOW}{_SELF}"),
    ("auto", rf"{_MAILS} von {_W} {_NOW}{_SELF} beantworten"),
    ("ask", rf"(?:bei|für) (?:{_MAILS} von )?{_W} {_NOW}{_ASKING}"),
    ("ask", rf"für {_W} nur (?:nach|mit) (?:nachfrage|rückfrage|freigabe) antworten"),
    ("ignore", rf"{_MAILS} von {_W} {_NOW}ignorieren"),
    ("ignore", rf"ignoriere (?:alle )?{_MAILS} von {_W}"),
    ("default", rf"(?:die )?regel (?:für|von) {_W} (?:löschen|entfernen|aufheben)"),
    ("default", rf"(?:lösche|entferne) die regel (?:für|von) {_W}"),
    ("default", rf"für {_W} (?:wieder )?(?:die )?standardregel"),
)
_COMPILED = tuple((rule, re.compile(form, re.I)) for rule, form in _FORMS)
_LEAD = re.compile(r"^(?:ace|okay|ok|gut)[,!]?\s+", re.I)
_TAIL = re.compile(r"[,]?\s+(?:bitte|sir|danke)$", re.I)
#: words that are part of a rule sentence, never of a sender's name
_RULE_WORDS = frozenset(
    "ab jetzt sofort immer nur automatisch selbst selber eigenständig allein alleine erst vorher zuerst "
    "fragen nachfragen nachfrage rückfrage freigabe antworten antworte beantworten beantworte ignorieren "
    "ignoriere mails mail e-mails e-mail emails nachrichten von für bei an die den regel standardregel "
    "wieder nicht nie niemals kein keine mehr".split()
)
#: does the sentence talk about a sender rule at all? (then it is ours — understood or asked back)
_TOPIC_RULE = re.compile(
    r"\b(?:automatisch|selbst|selber|eigenständig)\b.*\b(?:antwort\w*|beantwort\w*)\b"
    r"|\b(?:antwort\w*|beantwort\w*)\b.*\b(?:automatisch|selbst|selber)\b"
    r"|\b(?:erst|vorher|zuerst) (?:nach)?fragen\b|\bnur (?:nach|mit) (?:nachfrage|rückfrage|freigabe)\b"
    r"|\bignorier\w*\b.*\b(?:e-?mails?|mails?|absender)\b"
    r"|\b(?:e-?mails?|mails?|absender)\b.*\bignorier\w*\b|\b(?:standard)?regel\b.*\b(?:lösch\w*|entfern\w*"
    r"|aufheb\w*|für|von)\b",
    re.I,
)


def parse_rule(text: str) -> ToolCall | None:
    """``mail.sender_rule`` for a complete command; ``rule="unclear"`` for any other rule sentence; None
    when the sentence is not about sender rules at all."""
    text = " ".join((text or "").split())
    if not text or not _TOPIC_RULE.search(text):
        return None
    if text.endswith("?"):
        return ToolCall("mail.sender_rule", {"who": "", "rule": "unclear"})
    core = _TAIL.sub("", _LEAD.sub("", text.strip(" .!"))).strip(" .!")
    hits = [(rule, m) for rule, pattern in _COMPILED if (m := pattern.fullmatch(core))]
    who = hits[0][1].group("who") if hits else ""
    if len({rule for rule, _m in hits}) != 1 or any(w.lower() in _RULE_WORDS for w in who.split()):
        return ToolCall("mail.sender_rule", {"who": who, "rule": "unclear"})
    return ToolCall("mail.sender_rule", {"who": who, "rule": hits[0][0]})


def parse(text: str) -> ToolCall | None:
    raw = " ".join((text or "").lower().split())
    if not raw or not _TOPIC.search(raw) or not _ASK.search(raw) or _NOT.search(raw):
        return None
    return ToolCall("mail.inbox", {})
