"""What the core answers on Telegram itself.

* **Reminders, timers, „Was steht heute an?“** — ALWAYS here, also with the PC on: the same kernel parser
  as the PC's reflex, the entry goes into the core's own calendar (``core.db``), so it comes on time by
  Telegram while the PC is off (PLAN M6a, §17 „Erinnere mich morgen um 15 Uhr ans Gym → Telegram-Push um
  15:00“). The agenda with the PC on is answered BY the PC with these entries merged in (it knows what Noah
  set by voice).
* **Simple things with the PC off** — only a few fixed intents the code recognises (``answer_for``, Codex
  19.10.: no free text, not even one word, ever reaches Groq): the time, the date, arithmetic and „Was kannst
  du?“ / „Wer bist du?“ the code answers itself; small talk („Hallo“, „Danke“, „Wie geht's?“), „Erzähl mir
  einen Witz“ and „Gib mir Tipps zum Einschlafen“ (a fixed list of topics) go to Groq (``groq.py``) as a
  prompt WE write — Noah's sentence itself is never sent. On top, before any intent: none of
  „wir/ich/mein/uns“, no confidentiality word, no hit in a fixed list of topics and patterns, Latin letters
  only. Everything else is „gemerkt“ for the PC. The model never decides where a sentence goes, and it has
  no tools. The one exception: „Recherchiere X“ / „Such im Web nach X“ — X itself goes to
  Groq's web search, but only when the code finds none of „ich/mein/wir“, no link/number/e-mail and none
  of the sensitive topics (mail, PC, files, shop + business, trading, money). Video and general business
  ideas are fixed intents in free wording — only OUR prompt + a count go out. In
  Privat-Modus (the PC's state, reported over the link; unknown counts as on) nothing here is answered.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from ace_kernel import honesty
from ace_kernel.calendar import Calendar
from ace_kernel.reminders import BERLIN, day_bounds, day_text, parse, resolve, spoken_moment
from loguru import logger

STOPPED = "Not-Aus ist an — Erinnerungen lege ich erst nach /weiter an."
FROM_PC_TOO = " Was du am PC per Stimme eingetragen hast, sehe ich erst, wenn er an ist."
#: the PC mirrored its pending entries (``server_reminders``): named with the time of that list
FROM_PC_MIRROR = " (Einträge vom PC: Stand {when}.)"
TAG = "\n\n(kurze Antwort vom Server — der PC ist aus)"
RESEARCH_TAG = "\n\n(Web-Recherche vom Server über Groq, ungeprüft — der PC ist aus)"

_TOPICS = (
    # communication — never sent on the phone's word by a free model
    r"e-?mail|mail|postfach|posteingang|inbox|nachricht|schick|send|schreib|antwort|telegram|whatsapp|discord",
    # the PC itself
    r"oeffne|offne|start|schliess|beende|minimier|maximier|klick|tippe|eintipp|scroll|fenster|bildschirm|monitor"
    r"|desktop|pc|computer|laptop|rechner|programm|app|apps|browser|chrome|tab|mikro|lautstaerke|leiser|lauter"
    r"|musik|spotify|spiel|ace-?os|hud|screenshot|zwischenablage|fokus",
    # files
    r"datei|ordner|dokument|pdf|download|herunterlad|speicher|loesch|kopier|verschieb|upload|hochlad",
    # shop + business (sensitive)
    r"shop|shopify|bestell|order|kunde|kundin|produkt|preis|rabatt|umsatz|einnahm|ausgab|rechnung|angebot|lead"
    r"|crm|vertrag|gewerbe|steuer|business|firma|website|webseite|demo",
    # trading (sensitive) + live market data the model would invent
    r"trad|position|depot|boerse|aktie|krypto|crypto|bitcoin|btc|eth|ethereum|solana|kurs|chart|tradingview"
    r"|signal|journal|paper|makro|cpi|nfp|fomc|zins|markt",
    # money + accounts
    r"geld|bank|konto|ueberweis|zahl|bezahl|kauf|abo|passwort|kennwort|login|anmeld|2fa|pin|iban|karte"
    r"|gewinn|verlust|rendite|investi|anlage|schulden|kredit|gehalt|lohn|miete|versicher",
    # content
    r"clip|video|post|poste|youtube|tiktok|instagram|reel|short|kanal|caption|thumbnail|higgsfield|gamma"
    r"|lovable|canva|drive",
    # Ace's jobs, memory, data on the PC, live information
    r"auftrag|dev|programmier|agent|routine|recherch|such|find|google|news|nachrichten|neuigkeit|wetter"
    r"|brain|vault|notiz|gedaechtnis|merk|erinner|termin|kalender|timer|wecker|plan|briefing|status"
    r"|not-?aus|stopp|weiter|privat|limit|budget|kosten|server|backup|code|git",
)
_NEEDS_PC = re.compile(r"\b(?:" + "|".join(_TOPICS) + r")", re.I)
#: what a web search query may never touch: communication, the PC, files, shop + business, trading, money
_SENSITIVE = re.compile(r"\b(?:" + "|".join(_TOPICS[:6]) + r")", re.I)
_NUMBERS = {"eine": 1, "zwei": 2, "drei": 3, "vier": 4, "fuenf": 5, "sechs": 6, "sieben": 7, "acht": 8,
            "neun": 9, "zehn": 10}  # fmt: skip
_COUNT = r"\d{1,2}|" + "|".join(_NUMBERS)
_ASK = (
    r"^(?:bitte )?(?:(?:gib|nenn|zeig|sag|schreib) mir |hast du |was sind |ich (?:brauche|will) "
    r"|(?:recherchiere?|such|suche|finde?|sammle|sammel) (?:(?:mir|mal|bitte) )*"
    r"(?:(?:fuer|nach) (?:mich )?)?)?"
)
_WORDS = (
    rf"(?:(?:bitte|mal|die|deine|top|besten?|guten?|neuen?|ein paar|einige|{_COUNT}"
    r"|tollsten?|coolsten?|krassesten?|lustigsten?|kreativsten?|erfolgreichsten?|spannendsten?"
    r"|virale?n?|kreative?n?|lustige?n?|coole?n?)[ -])*"
)
_IDEAS = re.compile(
    _ASK + _WORDS + r"(?:(?:kurz)?video[ -]?ideen?|(?:clip|content|hook)[ -]?ideen?"
    r"|ideen? fuer (?:(?:kurz)?videos?|clips?|content|hooks?))$"
)
_BUSINESS = re.compile(
    _ASK + _WORDS + r"(?:(?:business|geschaefts|startup|nebenverdienst|side[ -]?hustle)[ -]?ideen?"
    r"|ideen? fuer (?:(?:ein|einen|eine) )?(?:business|geschaeft|startup|nebenverdienst|side[ -]?hustle))$"
)
BUSINESS_FOR = (
    "Gib Noah allgemeine Ideen für ein kleines Online-Business oder einen Nebenverdienst (je: die Idee in "
    "einem Satz + der erste Schritt). Kein Bezug auf ein bestehendes Geschäft. Als nummerierte Liste mit "
    "genau {n} Einträgen."
)
_TRENDS = re.compile(
    r"^was (?:trendet|ist angesagt) (?:gerade|aktuell|heute)(?: auf (?:tiktok|instagram|youtube))?$"
)
_IDEA_PAGES = ("/Hook-Bibliothek.md", "/Viral-Video-Playbook.md")
IDEAS_FOR = (
    "Gib Noah kurze Ideen für Kurzvideos (je: Hook in einem Satz + worum es geht), passend zu seinen "
    "Brain-Seiten. Als nummerierte Liste mit genau {n} Einträgen."
)
IDEAS = IDEAS_FOR.format(n=3)
MAX_IDEAS = 10
TRENDS = (
    "Fasse für Noah in höchstens fünf Stichpunkten zusammen, was laut seiner neuesten Video-Trends-Seite "
    "gerade trendet, und nenne das Datum der Seite."
)
_ME = re.compile(r"\b(?:mir|mich|dir|dich|noah\w*)\b")  # Codex: „mir wurde … diagnostiziert“
_MONEY = re.compile(_TOPICS[5])  # also inside compounds: „Nettogehalt“, „Tagesgeld“
_YEAR = re.compile(r"(?:19|20)\d\d")
_RESEARCH = re.compile(
    r"^(?:ace,? )?(?:bitte )?(?:recherchier\w*|such\w* (?:im (?:web|internet) )?nach) "
    r"(?:mal |bitte )?(?P<query>.{3,})$"
)
#: „<research> und schneid/mach/plane … <task for the PC>“ (PLAN §17 scenario): split at the LAST „und“ that
#: starts a PC verb, so a query like „Hunde und Katzen“ stays whole
_AND_THEN = re.compile(
    r"^(?P<query>.{3,}) und (?P<rest>(?:dann |danach |morgen |bitte )*(?:schneide?|mache?|erstelle?|plane?"
    r"|lege?|baue?|speichere?|schicke?|poste?) .+)$"  # real verb forms only: „Planeten“ is no „plan“ (Codex)
)
_PATTERNS = re.compile(
    r"https?://|www\.|\S@\S|\d[\d .,/-]{5,}\d|[€$£]|\beur\b|\beuro|\bdollar|\busd\b|^/",
    re.I,
)
_OP = r"(?:plus|minus|mal|geteilt durch|durch|\+|-|\*|x|/)"
_SUM = re.compile(r"^(?:wie ?viel|was) (?:ist|ergibt|macht) (\d{1,6}(?: " + _OP + r" \d{1,6}){1,3})$")
_OPS = {"plus": "+", "+": "+", "minus": "-", "-": "-", "mal": "*", "*": "*", "x": "*", "durch": "/", "/": "/"}
_TIPS = {
    "einschlafen": "zum Einschlafen", "schlafen": "für besseren Schlaf",
    "konzentration": "für mehr Konzentration", "konzentrieren": "für mehr Konzentration",
    "motivation": "für mehr Motivation", "stress": "gegen Stress",
    "entspannung": "zum Entspannen", "entspannen": "zum Entspannen", "lernen": "zum Lernen",
    "kochen": "zum Kochen", "ernaehrung": "für gesunde Ernährung", "laufen": "zum Laufen",
    "aufstehen": "zum frühen Aufstehen", "wasser": "um mehr Wasser zu trinken",
}  # fmt: skip
_TIP = re.compile(r"^gib mir (?:ein paar )?tipps? (?:zum|zur|fuer|gegen|beim) (?P<topic>[a-z]+)$")
_GREETINGS = re.compile(
    r"^(?:hallo|hi|hey|moin|servus|guten (?:morgen|tag|abend)|gute nacht|danke(?: dir| schoen| sehr)?|merci"
    r"|wie gehts|wie geht es dir|was geht)$"
)
_JOKE = re.compile(r"^erzaehl mir (?:einen|noch einen) witz$")
_TIME = re.compile(r"^(?:wie spaet ist es|wie viel uhr ist es)$")
_DATE = re.compile(
    r"^(?:welcher tag ist heute|welches datum (?:ist|haben wir) heute|der wievielte ist heute)$"
)
_WHO = re.compile(r"^wer bist du$")
_CAN = re.compile(r"^was kannst du(?: gerade)?$")
CAN = (
    "Dein PC ist aus — ich bin gerade nur der Server. Ich kann: Erinnerungen und Timer („Erinnere mich "
    "morgen um 15 Uhr ans Gym“), „Was steht heute an?“, „Recherchiere …“ (öffentliche Themen), "
    "„Gib mir drei Video-Ideen“, „Gib mir 5 Business-Ideen“, „Was trendet gerade?“, Uhrzeit, Datum, "
    "Rechnen, ein Witz, Tipps, /status, "
    "/stop. Alles andere merke ich mir für den PC."
)
WHO = "Ich bin Ace — gerade nur auf dem Server, weil dein PC aus ist."
#: the whole sentence: Latin letters, digits and plain punctuation — nothing is dropped silently before the
#: check (Codex round 3: „Hallo 客户…“ must never pass as „hallo“)
_CHARSET = re.compile(r"^[0-9A-Za-zÄÖÜäöüßÀ-ÖØ-öø-ÿ ,.?!+*/-]+$")
_OWN = re.compile(
    r"\b(?:wir|uns|unser\w*|ich|mein\w*|vertraulich\w*|geheim\w*|intern\w*|nda|insider\w*"
    # Codex 19.08: the same in English, and „privat“ — fail-closed: such a query only goes to the PC
    r"|confidential\w*|internal\w*|secret\w*|private?|privat\w*|proprietary)\b"
)
MAX_SIMPLE = 120
_WEEKDAY = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]
_MONTH = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
          "November", "Dezember"]  # fmt: skip


@dataclass(frozen=True)
class Simple:
    """A recognised intent: ``text`` is the answer itself, ``prompt`` what WE ask Groq, ``research`` a search
    query the code checked as public."""

    text: str | None = None
    prompt: str | None = None
    research: str | None = None
    brain: str | None = None
    long: bool = False  # a list of up to ten ideas: the longer answer limit (``GroqBrain.answer``)
    #: „recherchiere X und schneid mir morgen den Clip“ (PLAN §17): the research runs now, ``rest`` is the
    #: part only the PC can do — the whole sentence is kept for it as well
    rest: str | None = None


UNPROVEN = "Das kann ich vom Server aus nicht belegen — frag mich nochmal, wenn der PC an ist."


class _NothingDone:
    """The server model's empty action log: it ran no tool, so it proves nothing."""

    KEEP = 0

    def recent(self, n: int = 0) -> list[dict[str, Any]]:
        return []


_NOTHING_DONE = _NothingDone()


def _calc(expression: str) -> str:
    """„17 mal 23“ → „17 mal 23 ist 391.“ — integers, + − × ÷ with the usual precedence, no ``eval``."""
    tokens = expression.replace("geteilt durch", "durch").split()
    numbers = [int(t) for t in tokens[0::2]]
    ops = [_OPS[t] for t in tokens[1::2]]
    from fractions import Fraction

    values: list[Fraction] = [Fraction(numbers[0])]
    pending: list[str] = []
    for op, number in zip(ops, numbers[1:], strict=True):
        if op in "*/":
            if op == "/" and number == 0:
                return "Durch null teilen geht nicht."
            values[-1] = values[-1] * number if op == "*" else values[-1] / number
        else:
            pending.append(op)
            values.append(Fraction(number))
    result = values[0]
    for op, value in zip(pending, values[1:], strict=True):
        result = result + value if op == "+" else result - value
    if result.denominator == 1:
        return f"{expression} ist {result.numerator}."
    # never „1 durch 30000 ist 0“: a rounded value says so and keeps its first digits (Codex round 32)
    digits = f"{float(result):.6g}"
    about = "" if Fraction(digits) == result else "ungefähr "  # 10 durch 4 = 2,5 exactly
    return f"{expression} ist {about}{digits.replace('.', ',')}."


def answer_for(text: str, now: datetime) -> Simple | None:
    """The intent a sentence is, or None (→ the PC). Deterministic, fail-closed."""
    raw = text.strip()
    plain = " ".join(_plain(raw).split())
    if not plain or len(raw) > MAX_SIMPLE or not _CHARSET.match(raw):
        return None  # also every newline, tab and character outside the Latin set
    sentence = plain.removeprefix("ace, ").removeprefix("ace ").rstrip("?!. ").removesuffix(",").strip()
    if any(mark in sentence for mark in ".:;!?\"'()[]{}<>"):
        return None  # one sentence
    if (m := _SUM.match(sentence)) is not None:
        return Simple(text=_calc(m.group(1)))  # before the topic list: „zahl“ is no money here
    for pattern, kind in ((_IDEAS, "ideas"), (_BUSINESS, "business")):  # before research: „recherchiere …“
        if pattern.match(sentence):
            m = re.search(rf"\b(?:{_COUNT})\b", sentence)
            n = min(max(3 if m is None else _NUMBERS.get(m[0]) or int(m[0]), 1), MAX_IDEAS)
            if kind == "ideas":
                return Simple(prompt=IDEAS_FOR.format(n=n), brain="ideas")
            return Simple(prompt=BUSINESS_FOR.format(n=n), long=True)
    if (m := _RESEARCH.match(sentence)) is not None:  # before the topic list: „recherch“ is in it
        query, rest = m["query"], None  # the words that go out — „im Internet“ is no „intern“ (_OWN)
        if (both := _AND_THEN.match(query)) is not None:  # only the research part may ever leave
            query, rest = both["query"], both["rest"]
        numbers = re.findall(r"\d+", query)  # only a year like 2026 — never an amount or an ID
        if any(p.search(query) for p in (_OWN, _ME, _SENSITIVE, _MONEY, _PATTERNS)) or any(
            not _YEAR.fullmatch(n) for n in numbers
        ):
            return None
        return Simple(research=query, rest=rest)
    if _TRENDS.match(sentence):
        return Simple(prompt=TRENDS, brain="trends")
    local = now.astimezone(BERLIN)
    if _TIME.match(sentence):
        return Simple(text=f"Es ist {local:%H:%M} Uhr.")
    if _DATE.match(sentence):
        return Simple(
            text=f"Heute ist {_WEEKDAY[local.weekday()]}, der {local.day}. {_MONTH[local.month - 1]}."
        )
    if _OWN.search(plain) or _NEEDS_PC.search(plain) or _PATTERNS.search(plain):
        return None
    if _WHO.match(sentence):
        return Simple(text=WHO)
    if _CAN.match(sentence):
        return Simple(text=CAN)
    if (m := _GREETINGS.match(sentence)) is not None:
        return Simple(
            prompt=f"Noah schreibt dir vom Handy: „{m.group(0)}“. Antworte in einem kurzen, lockeren Satz."
        )
    if _JOKE.match(sentence):
        return Simple(prompt="Erzähl Noah einen kurzen, harmlosen Witz auf Deutsch (höchstens zwei Sätze).")
    if (m := _TIP.match(sentence)) is not None and m["topic"] in _TIPS:
        return Simple(prompt=f"Gib Noah drei kurze, praktische Tipps {_TIPS[m['topic']]}, als kurze Liste.")
    return None


def needs_pc(text: str) -> bool:
    """True = the sentence waits for the PC („gemerkt“) — everything the core does not recognise."""
    return answer_for(text, datetime.now(UTC)) is None


_PRIVATE_ON = re.compile(
    r"\bprivat\s*-?\s*modus\s+(an|ein|aktivier\w*|starten?)\b|\b(aktiviere|starte)\s+(den\s+)?privat\s*-?\s*modus\b"
)
#: lifting is the risky direction: only the WHOLE sentence as a plain command (no question, no „nicht“,
#: no extra clause — „Warum ist der Privat-Modus aus?“ never lifts it, Codex round 5)
_PRIVATE_OFF = re.compile(
    r"^(?:ace[,.]?\s+)?(?:bitte\s+)?(?:privat\s*-?\s*modus\s+(?:aus|ausschalten|deaktivieren|beenden)"
    r"|(?:schalte|mach)\s+(?:den\s+)?privat\s*-?\s*modus\s+aus|(?:deaktiviere|beende)\s+(?:den\s+)?privat\s*-?\s*modus)"
    r"(?:,?\s+bitte)?[.!]*$"
)


def _plain(text: str) -> str:
    """Lower case, umlauts spelt out, no accents — „Öffne“ and „Oeffne“ match the same stem."""
    lowered = text.lower().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    return unicodedata.normalize("NFKD", lowered).encode("ascii", "ignore").decode("ascii")


def asks_private_mode(text: str) -> bool:
    return bool(_PRIVATE_ON.search(" ".join(text.lower().split())))


def asks_private_off(text: str) -> bool:
    return bool(_PRIVATE_OFF.search(" ".join(text.lower().split())))


@dataclass(frozen=True)
class Own:
    """A sentence the core handles itself. ``agenda`` set: „Was steht … an?“ — with the PC on, the PC answers
    with these entries merged in."""

    text: str
    agenda: dict[str, Any] | None = None


class TelegramAnswers:
    def __init__(
        self,
        calendar: Calendar,
        *,
        killswitch: Any,
        brain: Any = None,
        clock: Callable[[], datetime] | None = None,
        mirror: Any = None,
        snapshot: Any = None,
    ) -> None:
        self._calendar = calendar
        self._snapshot = snapshot  # brain_snapshot.BrainSnapshotStore — the PC's mirrored brain pages
        self._mirror = mirror  # server_reminders.PcReminders — what the PC set by voice, as last mirrored
        self._kill = killswitch
        self._brain = brain  # GroqBrain — None: no key on the server, every question waits for the PC
        self._clock = clock or (lambda: datetime.now(UTC))

    @property
    def can_answer(self) -> bool:
        """A key AND the router allows Groq on the core right now (an expired review → no)."""
        if self._brain is None:
            return False
        model = getattr(self._brain, "model", None)
        return model is None or model() is not None

    def own(self, text: str, *, pc_known: bool) -> Own | None:
        """Reminders, timers and the agenda — always on the core. None: not one of them."""
        call = parse(text)
        if call is None:
            return None
        now = self._clock()
        if call.tool == "calendar.day":
            day = str(call.args.get("day") or "heute")
            start, end = day_bounds(day, now)
            entries = self._calendar.between(start, end)
            agenda = {
                "day": day,
                "date": start.date().isoformat(),  # the PC answers for THIS day, also if it gets it later
                "entries": [
                    {"at": e.starts_at.astimezone(UTC).isoformat(), "title": e.title} for e in entries
                ],
            }
            # the PC answers with ITS entries when it is on (``agenda``); this text is for the PC off
            as_of = self._mirror.as_of() if self._mirror is not None else None
            if as_of is not None:
                mirrored = self._mirror.between(start, end)
                from .server_reminders import as_of_text

                note = FROM_PC_MIRROR.format(when=as_of_text(as_of, now))
                return Own(day_text(day, [*entries, *mirrored]) + note, agenda)
            return Own(day_text(day, entries) + (FROM_PC_TOO if pc_known else ""), agenda)
        if self._kill.is_set():
            return Own(STOPPED)  # a new entry is a change: none while the Not-Aus holds (PLAN §12)
        try:
            if call.tool == "calendar.timer":
                minutes = int(call.args["minutes"])
                entry = self._calendar.add_timer(minutes)
                reply = f"Timer läuft: {minutes} {'Minute' if minutes == 1 else 'Minuten'}."
            else:
                moment = resolve(call.args, now)
                entry = self._calendar.add_reminder(str(call.args["text"]), moment)
                when = spoken_moment(moment, now)
                reply = f"Ich erinnere dich {when} — per Telegram, auch wenn der PC aus ist."
        except ValueError as exc:  # our own German texts (past time, no such hour, title too long)
            return Own(f"{exc}.")
        if self._kill.is_set():
            self._calendar.cancel(entry.id)
            return Own(STOPPED)
        logger.info("Telegram: Erinnerung/Timer auf dem Server angelegt")  # never the text (personal)
        return Own(reply)

    async def simple(self, text: str, allowed: Callable[[], bool] | None = None) -> str | None:
        """A recognised intent's answer — None: it waits for the PC. Groq only gets OUR prompt, and only
        while ``allowed()`` (checked again right before the request is sent)."""
        intent = answer_for(text, self._clock())
        if intent is None:
            return None
        if intent.text is not None:
            return intent.text
        if self._brain is None or (intent.prompt is None and intent.research is None):
            return None
        if allowed is not None and not allowed():
            return None
        if intent.research is not None:
            found = await self._brain.research(intent.research, allowed)
            # the research model may claim a deed of Ace's too (Codex round 32 r1); its links come from the
            # real search and cannot be itemised here — only Ace's own claims are checked
            if found and honesty.check(found, _NOTHING_DONE, said_by_noah=text, actor_only=True, links=False):
                found = UNPROVEN
            return f"{found}{RESEARCH_TAG}" if found else None
        context = ""
        if intent.brain is not None:
            context = self._brain_pages(intent.brain)
            if not context:
                return None  # no snapshot (yet): the PC answers from the vault itself
            answer = await self._brain.answer(intent.prompt, allowed, context=context)
        elif intent.long:
            answer = await self._brain.answer(intent.prompt, allowed, long=True)
        else:
            answer = await self._brain.answer(intent.prompt, allowed)
        grounds = f"{text}\n{context}"
        # only Ace's own deeds: „Die Römer haben Straßen gebaut“ is a fact, not a claim (r1 R1.21)
        if answer and honesty.check(answer, _NOTHING_DONE, said_by_noah=grounds, actor_only=True) is not None:
            logger.warning("Telegram: Server-Antwort mit unbelegter Behauptung/Link ersetzt")
            answer = UNPROVEN
        return f"{answer}{TAG}" if answer else None

    def rest_for_pc(self, text: str) -> str | None:
        """The part of an answered sentence only the PC can do („… und schneid mir morgen den Clip“)."""
        intent = answer_for(text, self._clock())
        return intent.rest if intent is not None else None

    def _brain_pages(self, kind: str) -> str:
        """The newest Video-Trends page (+ Hook-Bibliothek and Viral-Playbook for ideas) — only pages that are
        public AND that providers.yaml lets Groq see (``GroqBrain.public``), via ``prompt_context``."""
        if self._snapshot is None:
            return ""

        def pick(pages: list[Any]) -> list[Any]:
            trends = sorted((p for p in pages if "/Video-Trends-" in p.name), key=lambda p: p.name)[-1:]
            if kind == "trends":
                return trends
            return trends + [p for p in pages if p.name.endswith(_IDEA_PAGES)]

        return self._snapshot.prompt_context("groq", self._brain.public, max_chars=8000, pick=pick)
