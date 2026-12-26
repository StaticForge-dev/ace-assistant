"""Which kernel tools the voice brain may call, and how they look to the model (PLAN §7 "Tool-Routing",
Noah 2026-09-24: "er soll alles Mögliche öffnen können … deswegen ja auch auf PC rumklicken").

* **Only tools of the recognised domain** (PLAN §7): a sentence without an action word gets no tools at all
  (plain conversation stays as fast and cheap as before); an action sentence gets the tools of the domains it
  talks about (open, playback, windows, time, calendar, notes, focus) plus ``pc.do``.
* **Never a tool that reads foreign content** (``taint_source``): the brain's context holds only Noah's own
  sentences and Ace's own results, so its calls can run as Noah's (policy, approvals, kill switch and audit
  still apply per call in the executor). No files, no shell, no browser reading. One exception, ``SPOKEN``
: ``web.search`` — Ace speaks its result himself and
  the brain never sees it (``brain.py``, like business data), so the brain's context stays clean.
* **Names:** the OpenAI format allows no dots — ``apps.open`` is offered as ``apps_open`` and mapped back;
  an invented name is repaired only to a tool that was actually offered, otherwise it is refused.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ..reflex import normalize

DOMAINS = (
    (re.compile(r"oeffne|starte?|\bauf\b|zeig|gehe?\s+(?:auf|zu)|seite|webseite|app\b|programm"),
     ("apps.open",)),
    (re.compile(r"musik|song|lied|titel|track|lauter|leiser|lautstaerke|\bton\b|stumm|pause|pausier|weiter"
                r"|zurueck|skip|spiel|spotify"),
     ("media.control", "media.volume_set", "media.volume_step", "media.mute", "media.app_volume")),
    (re.compile(r"fenster|minimier|maximier|vollbild|gross|klein|schliess|schlie|bildschirm|monitor|schieb"
                r"|vordergrund|nach vorne|desktop|links|rechts|\btabs?\b|reiter"),
     ("window.focus", "window.minimize", "window.maximize", "window.restore", "window.close", "window.place",
      "window.minimize_all", "window.close_tabs")),
    (re.compile(r"ordner|datei|dokument|\bpdf|foto|bilder|download|explorer|pfad|\bwo\s+(?:ist|liegt|sind|hab)"
                r"|find\w*|such\w*|verschieb|kopier|umbenenn|anleg|zip\b|video\w*\s+(?:von|vom|aus)"),
     ("files.find", "files.open", "apps.open", "files.list", "files.mkdir", "files.move", "files.copy")),
    (re.compile(r"sperr|herunterfahr|ausschalt|neu\s*start|neustart|ruhezustand|standby|\bpc\s+aus\b"),
     ("system.lock", "system.power")),
    (re.compile(r"\buhr\b|spaet|uhrzeit"), ("time.now",)),
    (re.compile(r"erinner|termin|kalender|timer|wecker"),
     ("calendar.remind", "calendar.timer", "calendar.day")),
    (re.compile(r"notiz|notier|aufschreib|schreib\w*\s+auf"), ("notes.add",)),
    (re.compile(r"\bprompt"), ("prompt.draft",)),
    (re.compile(r"\bmerk|gedaechtnis|vergiss\s+(?:das\s+)?nicht|speicher"), ("memory.remember",)),
    (re.compile(r"\btrades?\b|trading|trader|\btrad(?:en|est|et)\b|getradet|position|scanner|playbook|\barena\b"),
     ("trading.status",)),
    (re.compile(r"telegram|nachricht\w*\s+(?:an\s+mich|aufs?\s+handy)|aufs?\s+handy"), ("telegram.send",)),
    (re.compile(r"fokus|konzentr|ablenk"), ("focus.start", "focus.stop", "focus.status")),
    (re.compile(r"\b(?:mach|erstell|generier|bau|produzier)\w*\b.*\b(?:video|clip|short)"),
     ("studio.short_video",)),
    (re.compile(r"roblox|in this town|mehrteil|a/b-abstimmung"), ("studio.roblox_video",)),
    (re.compile(r"\b(?:plan|post|veroeffentlich)\w*\b.*\b(?:videos?|clips?|shorts?)\b"),
     ("social.plan_clip",)),
    (re.compile(r"\b(?:mach|erstell|generier|mal)\w*\b.*\b(?:bild|foto|grafik)"), ("studio.image",)),
    # M9c: „öffne die Videos“ / „zeig mir das letzte Video“ — Ace's own files, never a new video
    (re.compile(r"\b(?:oeffne|zeig|spiel)\w*\b.*\b(?:video|videos|clip|clips|serie)"),
     ("studio.open_videos",)),
    (re.compile(r"reparier|beheb|\bfix|\bbug|fehler"), ("dev.repair",)),
    (re.compile(r"\bweb\b|internet|google|online|nachschau|nachguck|schau\w*\s+nach|such\w*|recherchier"
                r"|aktuell"),
     ("web.search",)),
    (re.compile(r"auftrag|projekt|recherchier|erstell|verkauf|analysier|jeden\s+tag|taeglich|nachmach"
                r"|mach\w*\s+(?:\w+\s+)?nach|reviews?|bewertung|amazon|roblox|etsy|kdp|blueprint|marktluecke"),
     ("projects.plan",)),
    (re.compile(r"fenster|uebersicht|auftraeg|gedaechtnis|aufrufe|views|zeitaufwand|konnektor|routine"
                r"|wochenplan|agenten"),
     ("projects.show", "memory.show_window", "content.overview", "analytics.videos", "analytics.time",
      "connectors.status", "agents.show", "routines.show", "calendar.week")),
    (re.compile(r"schritt|erklaer|was\s+muss\s+ich|wie\s+geht|auftraeg|auftrag"), ("projects.steps",)),
)  # fmt: skip
READS = (
    "projects.steps",
    "windows.read",
    "brain.read",
    "trading.status",
)
# du sicher?“, „was ist mit der Arena?“ and heard the same status every time — Claude (the only brain that
# may read ``sensitive``) now answers the question itself from it
#: the windows with business data (leads, dev, trading, revenue): only for the paid Claude brain (``wide``),
#: never a free one (PLAN §7, ``test_crm``); their result is spoken by Ace, never handed back to the model
#: (brain._returns_business_data)
WIDE_ONLY = (
    "crm.show_window", "dev.show_window", "trading.show_window", "analytics.revenue", "windows.read",
    "brain.read",
)  # fmt: skip
#: Always there for an action sentence: whatever needs looking and clicking inside a program.
ALWAYS = ("pc.do",)
#: Foreign-content tools the brain may still call: their result is spoken by Ace, never handed to the brain
SPOKEN = ("web.search",)
_TRADING_TALK = re.compile(
    r"\btrades?\b|trading|trader|\btrad(?:en|est|et)\b|getradet|position|\barena\b|scanner"
)
QUESTION_TOOLS = ("trading.status",)
#: reads written for the voice: when the model stays silent after them, Ace speaks the result himself
SPEAK_IF_SILENT = ("trading.status",)
#: An action sentence without a recognised domain most likely wants something opened.
FALLBACK = ("apps.open",)
#: An action sentence: a verb that asks Ace to DO something. Questions and chat get no tools.
_ACTION = re.compile(
    r"\b(oeffne\w*|starte?\w*|mach(?:e|en)?|schlie(ss|ß)\w*|zeig\w*|klick\w*|spiel\w*|pausier\w*|stopp\w*"
    r"|lauter|leiser|schreib\w*|such\w*|gehe?\s+(?:auf|zu|in|ins)|wechsel\w*|minimier\w*|schieb\w*"
    r"|verschieb\w*|erinner\w*|timer|notier\w*|notiz|fokus|tipp\w*|drueck\w*|scroll\w*|stell\w*|setz\w*"
    r"|hol\w*|leg\w*|beende\w*|navigier\w*|ruf\w*|lade?\w*|installier\w*|abspielen|weiter|zurueck|skip\w*"
    r"|springe?\w*|trag\w*|merk\w*|speicher\w*|nimm|pack\w*|vergiss|rechne\w*|kannst|koenntest"
    r"|erstell\w*|recherchier\w*|verkauf\w*|analysier\w*|bau\w*|finde?\w*|guck\w*|schau\w*|fix\w*"
    r"|plan\w*|bereite?\w*\s+vor|schick\w*|send\w*|reparier\w*|beheb\w*|korrigier\w*|fix\w*"
    r"|entwirf|entwerf\w*|formulier\w*"  # „entwirf mir einen Prompt“
    r"|erklaer\w*|was\s+muss\s+ich"
    r"|(?:will|moechte|haette\s+gerne?)\s+dass\s+du)\b"
)


def select(text: str, registry: Any, *, wide: bool = False) -> list[Any]:
    """The tool specs the brain gets for this sentence — possibly none. ``wide`` (Claude API brain, M9b):
    every voice tool, always, in one fixed order — Claude picks well from all of them, a sentence the
    patterns miss still reaches its tool, and the fixed list keeps the prompt cache warm."""
    if wide:
        names = list(dict.fromkeys(name for _, tools in DOMAINS for name in tools))
        specs = [registry.get(name) for name in (*names, *WIDE_ONLY, *ALWAYS)]
        # READS may read foreign text: allowed because after a read no tool runs in that sentence (brain.py)
        return [s for s in specs if s is not None and (s.taint_source is None or s.name in (*SPOKEN, *READS))]
    spoken = normalize(text)
    if not _ACTION.search(spoken):
        if not _TRADING_TALK.search(spoken):
            return []
        return [s for s in (registry.get(name) for name in QUESTION_TOOLS) if s is not None]
    names = [name for pattern, tools in DOMAINS if pattern.search(spoken) for name in tools] or list(FALLBACK)
    specs = [registry.get(name) for name in (*names, *ALWAYS)]
    return [s for s in specs if s is not None and (s.taint_source is None or s.name in SPOKEN)]


def wire_name(name: str) -> str:
    return name.replace(".", "_")


def schemas(specs: list[Any]) -> list[dict[str, Any]]:
    """OpenAI ``tools`` for the offered specs (description = the tool's own German one-liner)."""
    return [
        {
            "type": "function",
            "function": {"name": wire_name(s.name), "description": s.description, "parameters": s.params},
        }
        for s in specs
    ]


def resolve(wire: str, specs: list[Any]) -> str | None:
    """The registry name for a name the model used — only among the tools it was offered."""
    offered = {wire_name(s.name): s.name for s in specs}
    if wire in offered:
        return offered[wire]
    dotted = wire.replace("_", ".", 1)
    if dotted in offered.values():
        return dotted
    import difflib

    close = difflib.get_close_matches(wire, list(offered), n=2, cutoff=0.85)
    return offered[close[0]] if len(close) == 1 else None


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str  # as the model sent it (wire name)
    arguments: str  # raw JSON text from the model


@dataclass(frozen=True)
class ToolCalls:
    """What a streamed answer ended with instead of (or after) text: the model wants these calls run."""

    calls: tuple[ToolCall, ...]


#: The persona in tool mode: the model mostly answers with calls and Ace speaks the result himself, so the
#: long voice persona would only burn the free tier's tokens per minute.
TOOL_SOUL = (
    "Du bist Ace, Noahs Assistent auf seinem Windows-PC. Musst du doch etwas sagen: Deutsch, ein kurzer, "
    "lockerer Satz wie im Gespräch (Du-Form), erfinde nichts."
)
#: Appended to the persona when tools are offered (and only then: without tools the persona's own rule —
#: "you execute nothing" — stays true).
TOOLS_NOTE = (
    "\n\nWerkzeuge: Will Noah etwas geöffnet, gesteuert oder am PC erledigt haben, rufe Werkzeuge auf, statt "
    "zu antworten. Nennt er mehrere Dinge, rufe für JEDES ein eigenes Werkzeug auf, alle in derselben "
    "Antwort. Öffnen: immer apps_open — mit dem Namen, wie Noah ihn sagt (Programme und Seiten); "
    "kennt es den Namen nicht, mit der Startseite als https-Adresse (z. B. https://www.chefkoch.de). "
    "Ordner öffnen: apps_open mit dem Ordnernamen oder ganzen Pfad (C:\\…); weißt du den Ort nicht: erst "
    "files_find, dann apps_open mit dem Pfad. Dateien (PDF, Bild, Video, Musik, Office): mit Namen direkt "
    "apps_open (sucht selbst), sonst files_find; „öffne die zweite“ nach einer Suche: files_open mit path = "
    "Nummer („2“); verschieben/kopieren aus der Suche: nummer / ziel_nummer. Ordner anlegen/verschieben/"
    "kopieren: files_mkdir, files_move, files_copy. PC sperren: "
    "system_lock; Ruhezustand/Neustart/Herunterfahren: system_power. Will Noah einen Prompt für eine KI "
    "(„schreib mir einen Prompt für …“): prompt_draft, nie pc_do — du schreibst den Prompt selbst und "
    "vollständig in text (in einer Zeile, Absätze als \\n). Fehlt etwas Wichtiges: trotzdem ein Entwurf mit "
    "sinnvollen Annahmen und in frage EINE kurze Rückfrage. Scheitert ein Werkzeug, obwohl du "
    "weißt, was Noah meint (aus Brain oder Gespräch): sag genau das („Ich weiß, was du meinst — …, aber …“) "
    "und versuch den nächsten Weg; sag nie „kenne ich nicht“, wenn du es kennst. "
    "Soll in einem Programm "
    "etwas passieren (klicken, tippen, rechnen, einstellen), benutze pc_do: goal = Noahs ganzer Auftrag in "
    "seinen Worten, jeder zu tippende Text wörtlich, window = das Programm; rechne oder antworte dann nicht "
    "selbst. „Schreib …“ ohne Ziel, kurz nachdem du ein Programm geöffnet hast: genau diesen Text dort "
    "tippen (pc_do, window = dieses Programm), nie darüber plaudern. Fenster verschieben, Vollbild, "
    "verkleinern, minimieren, schließen: IMMER die window_-Werkzeuge, "
    "nie pc_do. Lautstärke EINER App (z. B. Spotify): media_app_volume. „Merk dir“ / „ins Gedächtnis“: "
    "memory_remember mit dem Fakt als ganzem Satz (was „das“ meint, aus dem Gespräch ausgeschrieben); "
    "Trades, Trading, Trader, Positionen, Scanner, Arena (= Claudes eigenes Paper-Trading-Konto, die "
    "„Claude-Arena“, oft als „Cloud Arena“ gehört — nie ein Spiel oder Programm): IMMER trading_status "
    "aufrufen, nie selbst antworten; "
    "Nachricht an Noah über Telegram / aufs Handy: IMMER telegram_send mit dem ganzen Text — nie Telegram "
    "öffnen, nie pc_do dafür; "
    "Video oder Bild machen: studio_short_video bzw. studio_image mit Noahs ganzem Wunsch (3D geht); eine "
    "Serie / mehrere zusammenhängende Videos: studio_short_video mit parts = Anzahl. Erst fertig, wenn "
    "es gemeldet wird; Roblox-Stil-Video / „In This Town“ / Mehrteiler mit Abstimmung: studio_roblox_video "
    "(wish, series = kurzer Name, part; Test in 180p, hd=True mit story = Nummer baut die volle Qualität) — "
    "auch bei „Roblox-Kurzvideo planen und bauen“, NIE projects_plan dafür; "
    "erfinde nie Links, Dateien oder Ergebnisse. Fertige Videos zeigen/öffnen: "
    "studio_open_videos (count = wie viele). Echt aussehende KI-Videos kosten über Higgsfield Geld: nie "
    "selbst starten — sag Noah, dass er „Mach mir ein KI-Video über …“ sagen kann, dann kommt erst die "
    "Preis-Karte. Fehler in dir selbst (Ace) beheben: sagt Noah Ja zu deinem eigenen "
    "Reparatur-Vorschlag, IMMER dev_repair; ohne Vorschlag — auch wenn er will, dass du selbst etwas Neues "
    "kannst oder dich änderst — sag ihm, er soll „Programmier dir …“ und den ganzen Wunsch in einem Satz "
    "sagen — nie projects_plan dafür, und bitte Noah nie, selbst Befehle auszuführen. Ist unklar, was Noah "
    "genau will, ruf KEIN "
    "Werkzeug auf, sondern frag "
    "kurz nach. "
    "Weiß Noah etwas nicht aus Gedächtnis/Brain oder will er etwas Aktuelles wissen („schau im Web nach“): "
    "web_search mit seiner Frage als ganzem Satz — das Ergebnis wird automatisch vorgelesen; nie apps_open "
    "oder pc_do zum Googeln. Großes Recherchieren UND Bauen/Erstellen bleibt projects_plan. "
    "„Notiz“: notes_add. Freigaben werden "
    "automatisch bei Noah abgefragt — erwähne sie nie. "
    "Fragt Noah nach den Schritten eines Auftrags („was muss ich machen“, „erklär mir Schritt 2“, „ich hab "
    "Schritt 1 falsch gemacht“): projects_steps — danach erklärst DU ihm genau den einen Schritt, nach dem "
    "er fragt (sonst den ersten offenen von Noah), in kurzen, einfachen Teilschritten (wohin, worauf "
    "klicken), und fragst, ob er fertig ist; nicht alle Schritte auf einmal vorlesen. "
    "Was in Noahs Brain auf einer Seite steht (die Brain-Auszüge nennen nur Teile oder Seitennamen): "
    "brain_read mit dem Seitennamen oder, ohne Namen, dem Thema — dann sagst du das Wichtigste in 2–4 "
    "gesprochenen Sätzen (keine Liste) und fragst, ob er mehr hören will; "
    "nie „liegt mir nicht vor“ und nie Noah nach dem Seitennamen fragen. "
    "Was in einem deiner eigenen Fenster steht (Dev, Trading, Mail, Shop, Umsatz, Videos, Kalender, "
    "Leads, System …) oder was ein Eintrag dort bedeutet: windows_read mit dem Fensternamen, dann erklärst "
    "du es Noah kurz in deinen Worten — nie „ich kann das Fenster nicht lesen“. "
    "Sonst nach einem Werkzeug-Aufruf keinen Text dazu."
)
