"""Reflex router: frequent commands without the LLM (port of Ace 1 ``brain/fastpath.py``).

The point is latency, not cost: "mach leiser" must not wait a second for a network call — for voice
control that is the difference between "use daily" and "never use".

Safety: the stop signals are checked first, before any correction and before anything else. Noah's
emergency stop must never depend on the brain being reachable, and never on a spelling helper.

Two kinds of stop:
* ``HUSH`` — "stopp", "halt", "sei still" …: Ace falls silent and drops the task running on the screen.
  Nothing is persisted; the next sentence works as always.
* ``STOP`` — only Noah's unambiguous "Not-Aus": the persisted kill switch (PLAN §12).
* ``RELEASE`` — "Not-Aus aufheben/aus/beenden": Noah lifts the kill switch himself.

The result is data, not action: a tuple of ``ToolCall`` for the kernel executor (policy, audit and
kill switch stay there), a ``Signal``, or ``None`` — no reflex knows the sentence and the
brain decides (M3). Nothing is guessed: a sentence is only answered if *every* part of it is
understood, so "öffne YouTube und Blablub" returns ``None`` instead of half an answer.
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field
from typing import Any

from .correct import ACE_NAMES, normalize, repair
from .targets import Targets


class Signal(enum.Enum):
    STOP = "stop"
    HUSH = "hush"
    RELEASE = "release"


#: "Not-Aus" recognised — trigger the kill switch, run nothing.
STOP = Signal.STOP
#: "Stopp"/"halt"/"sei still" — Ace falls silent and drops the running screen task; no kill switch.
HUSH = Signal.HUSH
RELEASE = Signal.RELEASE


@dataclass(frozen=True)
class ToolCall:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)


Result = Signal | tuple[ToolCall, ...] | None

# --- Stop, Not-Aus, lifting it ------------------------------------------------------------------
# Deliberately narrow: the word alone, repeated, or with the address. A "stopp" in the middle of a
# longer sentence ("stopp mal, kannst du ...") must NOT fire, otherwise the stop becomes unreliable.
_HUSH_WORD = r"(?:stopp?e?|halt|abbrechen|abbruch|schweig|sei\s+still|ruhe)"
#: Spoken forms of "Ace" that may address a stop — minus real German words ("Eis halt" is a sentence).
_STOP_NAMES = sorted(ACE_NAMES - {"eis"})
_ADDRESS = rf"^(?:hey\s+)?(?:(?:{'|'.join(_STOP_NAMES)})\s+)?"
#: Urgency after the stop word still means stop ("Ace stopp jetzt"); anything longer does not.
_STOP_TAIL = r"(?:\s+(?:jetzt|sofort|bitte|mal|schnell))?"
_HUSH = re.compile(rf"{_ADDRESS}{_HUSH_WORD}(?:\s+{_HUSH_WORD})*{_STOP_TAIL}$")
#: "Not-Aus" reaches the reflex as "not aus" (or "notaus"). Only the word itself — with the address,
#: repeated, "jetzt/sofort" or "aktivieren/auslösen" — never inside a sentence ("der Not-Aus ist aktiv").
_NOTAUS = r"not\s*aus"
_KILL = re.compile(
    rf"{_ADDRESS}{_NOTAUS}(?:\s+{_NOTAUS})*(?:\s+(?:jetzt|sofort|bitte|aktivieren|ausloesen|an))?$"
)
_RELEASE = re.compile(
    rf"{_ADDRESS}(?:bitte\s+)?(?:"
    rf"(?:den\s+)?{_NOTAUS}\s+(?:aufheben|aus|ausschalten|beenden|deaktivieren|loesen|zuruecksetzen|weg)"
    rf"|(?:heb|hebe)\s+(?:den\s+)?{_NOTAUS}\s+(?:wieder\s+)?auf"
    rf"|(?:beende|deaktiviere|loese|entferne)\s+(?:den\s+)?{_NOTAUS}"
    rf")(?:\s+(?:bitte|jetzt|wieder))*$"
)

#: Questions about what Ace himself said or meant („was hast du gerade gesagt?“, „was meintest du?“,
#: „wiederhol das“) — answered by the brain from the conversation and his own announcements.
_ABOUT_OWN_WORDS = re.compile(
    r"\b(?:was|wie|wann)\s+(?:hast|hattest)\s+du\b.*\b(?:gesagt|gemeint|angesagt|erzaehlt|gemeldet"
    r"|geschrieben)\b|\bwas\s+(?:meintest|meinst)\s+du\b|\bwiederhol\w*\b|\bnochmal\s+(?:sagen|erklaeren)\b"
)

# --- Notes (raw text, so the note keeps its spelling) -------------------------------------------
_NOTE = re.compile(r"^\s*(?:ace\s*[,:]?\s+)?(?:notiz|notiere)\s*[:,]?\s+(?P<text>.+)$", re.I | re.S)

# --- Microphone -----------------------------------------------------------------------------------
_MIC_OFF = re.compile(
    r"\b(mikro(fon)?\s*(aus|weg|zu|stumm)|hoer\s*(mal\s*)?weg|hoer\s+auf\s+zuzuhoeren|"
    r"nicht\s+mehr\s+zuhoeren|mute\s*dich|mach\s+dein\s+mikro\s+aus)\b"
)
_MIC_ON = re.compile(
    r"\b(mikro(fon)?\s*(an|wieder\s*an|auf)|hoer\s+wieder\s+zu|unmute|entmute|mach\s+dein\s+mikro\s+an)\b"
)

MIC_OFF, MIC_ON = _MIC_OFF, _MIC_ON

# --- Volume ---------------------------------------------------------------------------------------
#: Filler words that slip into spoken commands ("mach den Ton *wieder* an").
_FILL = r"(?:\s+(?:wieder|jetzt|mal|bitte|nochmal|kurz|einfach|schon))*"
# a bare "N Prozent" only as the whole command — „mein Akku ist bei 20 Prozent“ is no volume (Codex 31.64)
_VOL_SET = re.compile(
    r"^(?:(?:mach|stell\w*|setz\w*|dreh\w*)\s+)?(?:die\s+|den\s+)?(lautstaerke|volume|ton)\s+(?:bitte\s+)?"
    r"(?:auf\s+)?(\d{1,3})(?:\s*prozent)?(?:\s+bitte)?$"
    r"|^(?:(?:mach|stell\w*|setz\w*|dreh\w*)\s+(?:es\s+|das\s+)?)?(?:auf\s+)?(\d{1,3})\s*prozent(?:\s+bitte)?$"
)
_VOL_DOWN = re.compile(r"\b(leiser|runter|niedriger|reduzier\w*|verringer\w*)\b")
_VOL_UP = re.compile(r"\b(lauter|hoeher|erhoeh\w*|auf\s*dreh\w*)\b")
_MUTE_ON = re.compile(rf"\b(stumm|lautlos|ton{_FILL}\s+aus)\b")
_MUTE_OFF = re.compile(rf"\b(ton{_FILL}\s+an|nicht\s*mehr\s*stumm|stumm{_FILL}\s+aus|laut{_FILL}\s+an)\b")

#: a QUESTION about the Brain's content (Codex r1: „Dev-Auftrag: … im Vault“ is a command, keeps its parser)
_ABOUT_BRAIN = re.compile(
    r"^(?:(?:ace|sir)\s+)?(?:was|wie|wo|welche\w*|wann|hab|habe|hast|steht|stehen|gibt|weisst|kannst|sag|"
    r"erzaehl|lies|zeig)\b.*\b(?:im|in\s+(?:meinem|deinem|dem)|aus\s+(?:dem|meinem|deinem))\s+(?:brain|vault)\b"
)

# --- Media ----------------------------------------------------------------------------------------
_MEDIA_TOGGLE = re.compile(r"\b(pause|pausier\w*|weiter\s*spielen|play|abspielen|musik\s*an)\b")
_MEDIA_NEXT = re.compile(
    r"\b(naechst\w*|weiter|skip\w*|ueberspring\w*)\s+(?:(?:den|das|dieses|diesen|dem)\s+)?"
    r"(song|lied|titel|track)\b"
    r"|^(?:bitte\s+)?(?:naechst(?:er|es)?|weiter|skip|skippen|ueberspring\w*)(?:\s+bitte)?$"
)
_MEDIA_PREV = re.compile(r"\b(vorherig\w*|letzt\w*|zurueck)\s*(song|lied|titel|track)\b")

# --- Focus mode ("Ace, Fokus 30 Minuten", PLAN §10) -----------------------------------------------
_NUMBER_WORDS = {
    "zwei": 2, "drei": 3, "vier": 4, "fuenf": 5, "zehn": 10, "fuenfzehn": 15, "zwanzig": 20,
    "fuenfundzwanzig": 25, "dreissig": 30, "vierzig": 40, "fuenfundvierzig": 45, "fuenfzig": 50,
    "sechzig": 60, "neunzig": 90,
}  # fmt: skip
_FOCUS = r"fokus(?:\s*modus)?"
_FOCUS_STOP = re.compile(
    rf"\b{_FOCUS}\s+(?:aus|beenden|stopp?|ende|vorbei)\b|\b(?:beende|stoppe)\s+(?:den\s+)?{_FOCUS}\b"
)
_FOCUS_STATUS = re.compile(rf"\b{_FOCUS}\s+status\b|\bwie\s+lange\s+(?:noch\s+)?(?:im\s+)?fokus\b")
_NUMBER = "|".join([r"\d{1,3}", *sorted(_NUMBER_WORDS, key=len, reverse=True)])
_FOCUS_START = re.compile(
    rf"\b{_FOCUS}\s+(?:an\s+)?(?:fuer\s+)?"
    rf"(?:(?P<n>{_NUMBER})\s*(?P<unit>min\w*|stunden?)"
    r"|(?P<half>(?:eine\s+)?halbe\s+stunde)|(?P<hour>eine\s+stunde))\b"
)


#: PLAN §10 clipboard: shown in a window, never read aloud
_CLIPBOARD_SHOW = re.compile(
    r"\b(?:zeig|oeffne|was\s+ist\s+in)\w*\s+(?:mir\s+)?(?:die\s+|meine\s+|der\s+|meiner\s+)?zwischenablage\b"
)

_FOCUS_TOPIC = re.compile(r"\b(trading|content|business)\b")


def _focus_minutes(m: re.Match[str]) -> int | None:
    """Minutes within the tool's 1–240 range, else ``None`` (out of range → the brain answers)."""
    if m["half"]:
        return 30
    if m["hour"]:
        return 60
    n = int(m["n"]) if m["n"].isdigit() else _NUMBER_WORDS[m["n"]]
    minutes = n * 60 if m["unit"].startswith("stunde") else n
    return minutes if 1 <= minutes <= 240 else None


# --- Misc -----------------------------------------------------------------------------------------
# Date questions are left to the brain: ``time.now`` only knows the time.
_TIME = re.compile(r"\b(wie\s*spaet|uhrzeit|wie\s*viel\s*uhr)\b")
_MINIMIZE_ALL = re.compile(r"\b(alle?\s*fenster\s*(minimier\w*|weg)|zeig\w*\s*(mir\s*)?(den\s*)?desktop)\b")

# --- Open app / site ------------------------------------------------------------------------------
_OPEN = re.compile(
    r"^(?:oeffne|starte|start|zeig\w*\s+mir|geh\w*\s+(?:auf|zu)|mach\s+auf)\s+(?P<rest>.+)$"
    r"|^mach\s+(?P<rest_auf>.+?)\s+auf$"
)
#: Verb at the end: "kannst du bitte youtube und twitch oeffnen" (runs before aliasing, so both forms).
_OPEN_VERB_LAST = re.compile(r"^(?P<rest>.+?)\s+(?:oeffnen?|starten?|auf\s*machen)(?:\s+(?:und\s+)?bitte)?$")
#: "oeffne youtube in chrome" — only sites are considered, the hint itself is cut off.
_IN_BROWSER = re.compile(r"\s+(?:in|im|mit)\s+(?:chrome|browser|firefox|edge)$")
_IN_EXPLORER = re.compile(r"\s+(?:in|im|mit)\s+(?:dem\s+|den\s+)?(?:datei\s*)?explorer$")
_NEGATION = re.compile(r"\b(nicht|kein\w*|nie)\b")
_SCREEN = re.compile(
    r"\s*\b(?:auf|am|im)?\s*(?:dem|den|der)?\s*"
    r"(?P<screen>links|linken|linke|rechts|rechten|rechte|haupt|hauptbildschirm|"
    r"zweiten|zweitbildschirm|nebenschirm|anderen)\b"
    r"(?:\s+(?:bildschirm|monitor|schirm))?"
)
_SCREEN_KEY = {
    "links": "links",
    "linken": "links",
    "linke": "links",
    "rechts": "rechts",
    "rechten": "rechts",
    "rechte": "rechts",
    "haupt": "haupt",
    "hauptbildschirm": "haupt",
    "zweiten": "neben",
    "zweitbildschirm": "neben",
    "nebenschirm": "neben",
    "anderen": "neben",
}

#: Clause separators after normalisation (commas were turned into "und" before).
_SPLIT = re.compile(r"\s+(?:und\s+dann|und\s+danach|und|sowie|dann|danach|plus)\s+")
_COMMA = re.compile(r"(?<!\d)\s*[,;&+]\s*|\s*[,;&+]\s*(?!\d)")

#: Words a spoken command often starts with; skipped so the verb is found ("hey ace, bitte öffne …").
#: "und" is here because commas become "und": "Moin, Ace, öffne …" → "moin und ace und oeffne …".
_LEAD_FILLER = frozenset(
    {"und", "hey", "hi", "hallo", "moin", "servus", "yo", "ok", "okay", "also", "bitte", "mal", "jetzt",
     "doch", "kannst", "koenntest", "wuerdest", "du", "mir", "einmal", "schnell", "noch", *ACE_NAMES}
)  # fmt: skip
#: Words around a target that are not part of its name ("öffne mir bitte die YouTube").
_TARGET_FILLER = frozenset(
    {
        "die",
        "den",
        "das",
        "der",
        "dem",
        "mir",
        "mal",
        "einmal",
        "bitte",
        "noch",
        "auch",
        "jetzt",
        "kurz",
        "mein",
        "meinen",
        "meine",
    }  # fmt: skip
)


def _strip_lead(words: list[str]) -> list[str]:
    i = 0
    while i < len(words) and words[i] in _LEAD_FILLER:
        i += 1
    return words[i:]


def _single_action(clause: str) -> ToolCall | None:
    """One non-open reflex, in Ace 1 precedence (focus first, new in Ace 2): mic → volume → time →
    minimise → media."""
    if _CLIPBOARD_SHOW.search(clause):
        return ToolCall("clipboard.show", {})
    if _FOCUS_STOP.search(clause):
        return ToolCall("focus.stop", {})
    if _FOCUS_STATUS.search(clause):
        return ToolCall("focus.status", {})
    if m := _FOCUS_START.search(clause):
        minutes = _focus_minutes(m)
        if not minutes:
            return None
        topic = _FOCUS_TOPIC.search(clause[m.end() :])  # „Fokus 30 Minuten Content“
        return ToolCall("focus.start", {"minutes": minutes, **({"topic": topic[1]} if topic else {})})
    if _MIC_ON.search(clause):
        return ToolCall("voice.mic_mute", {"muted": False})
    if _MIC_OFF.search(clause):
        return ToolCall("voice.mic_mute", {"muted": True})
    if (m := _VOL_SET.search(clause)) and 0 <= int(m.group(2) or m.group(3)) <= 100:
        return ToolCall("media.volume_set", {"percent": int(m.group(2) or m.group(3))})
    if _MUTE_OFF.search(clause):
        return ToolCall("media.mute", {"muted": False})
    if _MUTE_ON.search(clause):
        return ToolCall("media.mute", {"muted": True})
    if _VOL_DOWN.search(clause):
        return ToolCall("media.volume_step", {"direction": "down", "step": 15})
    if _VOL_UP.search(clause):
        return ToolCall("media.volume_step", {"direction": "up", "step": 15})
    if _TIME.search(clause):
        return ToolCall("time.now", {})
    if _MINIMIZE_ALL.search(clause):
        return ToolCall("window.minimize_all", {})
    for pattern, action in ((_MEDIA_PREV, "previous"), (_MEDIA_NEXT, "next"), (_MEDIA_TOGGLE, "play_pause")):
        if pattern.search(clause):
            return ToolCall("media.control", {"action": action})
    return None


def _take_screen(phrase: str) -> tuple[str, str]:
    """Pull "links"/"rechts"/… out of the phrase. Returns (rest, screen); "haupt" when Noah said nothing."""
    match = _SCREEN.search(phrase)
    if match is None:
        return phrase, "haupt"
    rest = f"{phrase[: match.start()]} {phrase[match.end() :]}".strip()
    return rest, _SCREEN_KEY.get(match["screen"], "haupt")


def _open_call(phrase: str, targets: Targets) -> ToolCall | None:
    """``apps.open`` for one target phrase — only if it resolves to a known key."""
    if _NEGATION.search(phrase):
        return None
    phrase, screen = _take_screen(phrase)
    sites_only = bool(_IN_BROWSER.search(phrase))
    in_explorer = bool(_IN_EXPLORER.search(phrase))
    words = _IN_EXPLORER.sub("", _IN_BROWSER.sub("", phrase)).split()
    while words and words[0] in _TARGET_FILLER:
        words.pop(0)
    while words and words[-1] in _TARGET_FILLER:
        words.pop()
    # "den Ordner ClipCutter" / "den ClipCutter-Ordner" / "ClipCutter im Explorer" → the folder, not the app
    want_folder = in_explorer or bool(words and (words[0] == "ordner" or words[-1] == "ordner"))
    if words and words[0] == "ordner":
        words.pop(0)
        while words and words[0] in _TARGET_FILLER:
            words.pop(0)
    if words and words[-1] == "ordner":
        words.pop()
    key = targets.resolve_folder(" ".join(words)) if want_folder else None
    if want_folder and key is None:
        return None
    key = key or targets.resolve(" ".join(words), sites_only=sites_only)
    if not key:
        return None
    args = {"target": key} if screen == "haupt" else {"target": key, "screen": screen}
    return ToolCall("apps.open", args)


_POLITE = frozenset({"bitte", "danke", "dankeschoen", "mal", "sofort", "schnell", "jetzt", "kurz", "gerne"})
_FOR_ME = re.compile(r"\s+fuer\s+(?:mich|uns)\b")
#: "mach Twitch an" — only for a known target (``_match_clause``): "mach die Musik an" stays media.
_OPEN_AN = re.compile(r"^mach\w*\s+(?P<rest>.+?)\s+an$")


def _names_an_app(text: str, targets: Targets) -> bool:
    """Does the sentence name a program (from apps.yaml or installed) — short ("vlc") and multi-word names
    ("obs studio") too, always on word boundaries (Codex review 2026-09-25)?"""
    padded = f" {text} "
    return any(name and f" {name} " in padded for name in (*targets.apps, *targets.installed))


def _clauses(text: str) -> list[str]:
    """Split into clauses; a verb at the very end ("… youtube und twitch oeffnen", "mach … auf") is
    moved up front first, so every target after the split inherits it."""
    words = _strip_lead(_FOR_ME.sub("", text).split())
    sentence = " ".join(words)
    if (m := _OPEN.match(sentence)) and m["rest_auf"]:
        sentence = f"oeffne {m['rest_auf']}"
    elif not m and (m := _OPEN_VERB_LAST.match(sentence)):
        sentence = f"oeffne {m['rest']}"
    return [c for c in _SPLIT.split(sentence) if c and not set(c.split()) <= _POLITE]


_ASKING = frozenset({"time.now", "focus.status", "clipboard.show"})
#: Negations that ARE the command („nicht mehr stumm“, „hör nicht mehr zu“).
_NEGATED_COMMANDS = re.compile(r"nicht\s*mehr\s*(?:stumm|zuhoeren)")
_QUESTION = re.compile(r"^(?:was|wie|warum|wieso|weshalb|wann|wer|welche\w*|bedeutet|heisst)\b")
#: „Die Lautstärke liegt bei 20 Prozent“ describes, it does not ask Ace to act (Codex r1 R1.16).
_STATEMENT = re.compile(r"\b(?:ist|liegt|steht|war|lag|stand|sind|hat|hatte|bleibt)\b")


def _not_a_command(text: str) -> bool:
    """A negated or question sentence never runs a reflex that changes something."""
    return bool(
        _NEGATION.search(_NEGATED_COMMANDS.sub(" ", text)) or _QUESTION.match(text) or _STATEMENT.search(text)
    )


def _match_clause(clause: str, targets: Targets, carry_open: bool) -> tuple[ToolCall | None, bool]:
    """Returns (call, whether a following verbless clause is another open target)."""
    words = _strip_lead(repair(clause).split())
    text = " ".join(words)
    if not text:
        return None, False
    if m := _OPEN.match(text):
        if call := _open_call(m["rest"] or m["rest_auf"], targets):
            return call, True
    if (m := _OPEN_AN.match(text)) and (call := _open_call(m["rest"], targets)):
        return call, True
    if (call := _single_action(text)) and call.tool not in _ASKING and _not_a_command(text):
        # „Beende den Fokus nicht“, „Was bedeutet Fokus 30 Minuten?“ — the brain decides (Codex 31.64)
        return None, False
    if call:
        if call.tool.startswith("media.volume") or call.tool == "media.mute":
            if _names_an_app(text, targets):
                return None, False
        return call, False
    if carry_open:  # "öffne YouTube und Twitch": "twitch" inherits the verb
        if call := _open_call(text, targets):
            return call, True
    return None, False


def _folder_request(raw: str, targets: Targets) -> ToolCall | None:
    """One clause that opens one of Noah's named folders — before the domain reflexes (shop, mail …)."""
    clauses = _clauses(normalize(_COMMA.sub(" und ", raw)))
    if len(clauses) != 1:
        return None
    text = " ".join(_strip_lead(repair(clauses[0]).split()))
    if not (m := _OPEN.match(text)):
        return None
    call = _open_call(m["rest"] or m["rest_auf"], targets)
    if call is None or call.args.get("target") not in set(targets.folders.values()):
        return None
    return call


def match(text: str, targets: Targets) -> Result:
    """Check a command against the reflexes.

    Returns a ``Signal`` (``STOP``/``HUSH``/``RELEASE`` — nothing else runs), a tuple of tool calls in
    spoken order, or ``None`` (no reflex; the brain decides). Pure function without I/O — well below 5 ms.
    """
    raw = (text or "").strip()
    if not raw:
        return None

    # 1. The stop signals first. Always. Before any correction. Lifting before the Not-Aus itself:
    #    "Not-Aus aus" must never read as a second Not-Aus.
    spoken = normalize(raw)
    if _RELEASE.match(spoken):
        return RELEASE
    if _KILL.match(spoken):
        return STOP
    if _HUSH.match(spoken):
        return HUSH

    if _ABOUT_OWN_WORDS.search(spoken):
        return None

    if re.search(r"ordner|explorer", spoken) and (folder := _folder_request(raw, targets)):
        return (folder,)

    # 2. Notes take the rest of the sentence verbatim ("Notiz: lauter Musik und Pause" is a note).
    if note := _NOTE.match(raw):
        return (ToolCall("notes.add", {"text": note["text"].strip()}),)
    from .brain import parse_note

    if brain_note := parse_note(raw):
        return (brain_note,)
    # 2'. Long-term memory („Merk dir, dass …“) keeps the sentence whole, like a note.
    from .memory import parse as parse_memory  # local import: memory imports ToolCall from here

    if remembered := parse_memory(raw):
        return (remembered,)
    from .telegram import parse as parse_telegram

    if message := parse_telegram(raw):
        return (message,)
    if _ABOUT_BRAIN.search(spoken):
        return None
    # 2''. Orders for the Auftrags-Agent („Auftrag: …“, „Los“, „Brich den Auftrag ab“) — before the agents
    # reflex, which would read „den Auftrag“ as the agent's alias; the goal stays whole, like a note.
    from .dev import parse as parse_dev  # Dev agent („Dev-Auftrag: …“) — before orders and agents

    if dev_call := parse_dev(raw):
        return (dev_call,)
    from .projects import parse as parse_projects  # local import: projects imports ToolCall from here

    if project_call := parse_projects(raw):
        return (project_call,)
    # 2'''. Agents („Pausier den Trader“) — only when the sentence names exactly one known agent.
    from .agents import parse as parse_agents  # local import: agents imports ToolCall from here

    if agent_call := parse_agents(raw):
        return (agent_call,)
    # 2''''. Routines („Nimm eine Routine auf: Morgen“, „Starte die Routine Morgen“).
    from .routines import parse as parse_routines  # local import: routines imports ToolCall from here

    if routine_call := parse_routines(raw):
        return (routine_call,)

    # 2b. Reminders and timers take the whole sentence too ("erinner mich morgen an X und Y" is one reminder).
    from .reminders import parse as parse_reminder  # local import: reminders imports ToolCall from here

    if reminder := parse_reminder(raw):
        return (reminder,)

    # 2c. News and briefings, also whole-sentence ("was gibt's Neues zu Bitcoin?"). After reminders,
    # so "erinner mich an die Nachrichten" stays a reminder.
    from .news import parse as parse_news

    if headline := parse_news(raw):
        return (headline,)

    from .macro import parse as parse_macro

    if calendar := parse_macro(raw):
        return (calendar,)

    # 2c''. Questions about the mailbox (M6b) — whole sentence, never to the brain (mail is sensitive).
    from .mail import parse as parse_mail
    from .mail import parse_rule as parse_mail_rule

    if rule := parse_mail_rule(raw):
        return (rule,)
    if inbox := parse_mail(raw):
        return (inbox,)
    # 2c'''. The shop (M6c) — whole sentence, never to the brain (shop data is sensitive).
    from .shop import parse as parse_shop

    if shop := parse_shop(raw):
        return (shop,)
    # 2c''''. The CRM (leads for website sales) — whole sentence, never to the brain (business data).
    from .crm import parse_all as parse_crm

    if leads := parse_crm(raw):
        return leads
    # 2c''''. Clips (M6d) — a link stays one piece, never split at "und".
    from .content import parse as parse_content

    if content := parse_content(raw):
        return (content,)
    # 2c'''''. Revenue / video numbers (M6e).
    from .analytics import parse as parse_analytics

    if numbers := parse_analytics(raw):
        return (numbers,)
    # 2c. The vault run (M6f).
    from .brain import parse as parse_brain

    if vault_run := parse_brain(raw):
        return (vault_run,)
    # 2c'. The connector hub (M6i) — "Such in Google Drive nach …" keeps its text in one piece.
    from .connectors import parse as parse_connectors

    if hub := parse_connectors(raw):
        return (hub,)
    from .studio import parse as parse_studio

    if studio := parse_studio(raw):
        return (studio,)
    # Paper trading (M6g) — numbers stay in one piece („Stop 61.000“).
    from .trading import parse as parse_trading

    if paper := parse_trading(raw):
        return (paper,)

    # 2d. Screen actions keep the rest of the sentence verbatim as their target ("klick auf Speichern
    # unter" is ONE element, not two clauses) — M2b, PLAN §10.
    from .pointer import parse as parse_pointer  # local import: pointer imports ToolCall from here

    if pointer := parse_pointer(raw):
        return (pointer,)

    # 3. Everything else, clause by clause. Commas separate like "und" ("YouTube, Twitch und Reddit").
    calls: list[ToolCall] = []
    carry_open = False
    for clause in _clauses(normalize(_COMMA.sub(" und ", raw))):
        call, carry_open = _match_clause(clause, targets, carry_open)
        if call is None:
            return None  # one part not understood → no guess for the whole sentence
        calls.append(call)
    return tuple(calls) or None
