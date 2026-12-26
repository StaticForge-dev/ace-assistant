"""Ace never says something happened that did not.

Deterministic, not a prompt: every sentence the brain wants to speak — and every message it wants to send
Noah — passes :func:`check` first.

* **Links and file paths** must equal (whole, not as a prefix) one from Noah's own words or from a
  SUCCESSFUL result in the :class:`~ace_desktop.action_log.ActionLog`; an error text that echoes a link
  vouches for nothing (Codex M9a r1). The free model invented ``https://example.com/…`` on 6.11.
* **Claims of a finished action** („erstellt“, „geschickt“, „Erledigt!“ …) need a successful entry whose tool
  fits both the object (video → studio …) and the action (sending needs a send, not a read). Questions and
  negations („Hast du …?“, „… nicht gelöscht“) are no claims.

A sentence that fails is replaced by :data:`HONEST` — Ace says he has no proof and offers to do it.
Limits (deliberate): a claim about an action whose finish is not logged yet (``projects.plan``,
``dev.start``, ``studio.video``) is always replaced — too careful, never a lie.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

#: Tools that only START work (the result comes later as a ``result`` entry): their call never backs a claim.
ASYNC_TOOLS = frozenset(
    {
        "studio.short_video",
        "studio.roblox_video",
        "studio.image",
        "studio.video",
        "projects.plan",
        "dev.start",
    }
)

HONEST = "Moment, das kann ich nicht belegen: dafür habe ich kein echtes Ergebnis. Soll ich es jetzt machen?"
GATE_TEXT = "Behauptung ohne Beleg ersetzt"  # what the log keeps of a caught lie: never its words (Codex)

#: file endings a path or a bare name is recognised by — the same list everywhere (r1 R1.17)
_EXT = r"(?:mp4|mov|webm|mkv|png|jpe?g|gif|mp3|wav|pdf|txt|html?|zip|docx?|xlsx?|csv|pptx?)"

_LINK = re.compile(
    r"https?://[^\s<>\"'`)\]]+"  # a URL
    r"|\bfile:///?[^\s<>\"'`)\]]+"  # a file URI (round 32)
    r"|(?:%\w+%|~)[\\/][^\s<>\"'`|?*]+"  # %USERPROFILE%\… or ~\… (round 32)
    r"|(?<![\w.])\.{1,2}\\[^\s<>\"'`|?*]+"  # .\videos\x.mp4 (round 32)
    # a file (spaces in names ok)
    r"|\b[A-Za-z]:[\\/](?:[^\\/:*?\"<>|\r\n]+[\\/])*[^\\/:*?\"<>|\r\n]*?\.[A-Za-z0-9]{2,5}\b"
    r"|\b[A-Za-z]:[\\/][^\s<>\"'`|?*]*"  # a folder path
    # a UNC file whose share/folders have spaces — never only its trusted prefix (round 32)
    r"|\\\\(?:[^\\/:*?\"<>|\r\n]+[\\/])+[^\\/:*?\"<>|\r\n]*?\.[A-Za-z0-9]{2,5}\b"
    r"|\\\\[^\s<>\"'`|?*]+"  # a UNC path
    r"|\bwww\.[\w-]+(?:\.[\w-]+)+[^\s<>\"'`)\]]*"  # www.… without a scheme
    r"|\b[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}/[^\s<>\"'`)\]]+"  # host.tld/path without a scheme
    # relative / POSIX paths to a media or document file (Codex r2): ./a.mp4, videos/x/clip.mp4, /tmp/y.png
    rf"|(?<![\w.:/\\])(?:\.{{1,2}}/|/)?(?:[\w.-]+/)+[\w.-]+\.{_EXT}\b"
    rf"|(?<![\w.:/\\])/[\w.-]+\.{_EXT}\b"  # /fake.pdf right under the root (round 32)
    # a bare domain with a common ending („Download: erfunden.de“, round 32), always the WHOLE host
    # („trusted.de.EVIL.site“, R1.15/R2.09); „ASP.NET“, „System.IO“, „console.info(“ are names (R1.14/R2.08)
    r"|(?<![\w.@/-])[\w-]+(?:\.[\w-]+)*\.(?:de|com|net|org|io|app|me|tv|co|info|eu|at|ch|ly|gg|dev|ai|xyz)"
    r"(?:\.[\w-]+)*\b(?<!(?-i:\.[A-Z]{2}))(?<!(?-i:\.[A-Z]{3}))(?<!(?-i:\.[A-Z]{4}))(?![\w-]|\.[\w-]|\()",
    re.I,
)
_TRAILING = ".,;:!?…)»“\"'`"

# participles, German simple past and English (round 32: „Ich erstellte drei Clips“, „I've sent …“)
_SEND = (
    r"geschickt|gesendet|verschickt|weitergeleitet|zugestellt|geliefert|schickte|sendete|verschickte"
    r"|sent|emailed|delivered|forwarded"
)
_MAKE = (
    r"erstellt|gemacht|generiert|gerendert|produziert|geschnitten|gebaut|angelegt|aufgenommen|gemalt"
    r"|erstellte|generierte|renderte|produzierte|baute|created|generated|rendered|built|recorded"
)
_SAVE = r"gespeichert|abgelegt|eingetragen|notiert|gemerkt|speicherte|notierte|saved|stored"
_OPEN = r"ge(?:ö|oe)ffnet|gestartet|(?:ö|oe)ffnete|startete|opened|launched"
_POST = r"hochgeladen|gepostet|ver(?:ö|oe)ffentlicht|geplant|postete|uploaded|posted|published|scheduled"
_DELETE = r"gel(?:ö|oe)scht|entfernt|abgesagt|l(?:ö|oe)schte|deleted|removed|cancell?ed"
_BUY = r"gekauft|bestellt|bezahlt|kaufte|bestellte|bezahlte|bought|ordered|paid"
_DONE = r"fertig|erledigt|bereit|existiert|geschafft|finished|done|ready"
_VERBS = "|".join((_SEND, _MAKE, _SAVE, _OPEN, _POST, _DELETE, _BUY, _DONE))
_DEEDS = "|".join((_SEND, _MAKE, _SAVE, _OPEN, _POST, _DELETE, _BUY))  # „ich bin bereit“ is no deed
_NEGATION = re.compile(
    rf"\b(?:nicht|nie|niemals|not|never|haven't|hasn't|didn't|wasn't|weren't|isn't|aren't)\s+"
    rf"(?!(?:nur|blo(?:ß|ss)|lediglich|allein|einfach|only|just)\b)(?:\S+\s+)?(?:{_VERBS})\b"
    rf"|(?<!für\s)(?<!mit\s)(?<!ohne\s)(?<!um\s)(?<!aus\s)(?<!von\s)(?<!zu\s)\bkein\w*\s+(?:\S+\s+)?(?:{_VERBS})\b",
    re.I,
)
_CLAIM = re.compile(
    rf"\b(?:habe|hab|hat|haben|hast|ist|sind|wurde|wurden|war|waren)\b[^.!?]{{0,80}}?\b(?:{_VERBS})\b"
    # „Ich erstellte …“, „I've sent …“, „It's done“ (round 32)
    rf"|\b(?:ich|wir|i|i've|we|we've)\b[^.!?]{{0,40}}?\b(?:{_DEEDS})\b"
    rf"|\b(?:it's|it\s+is|has\s+been|have\s+been|was|were)\b[^.!?]{{0,60}}?\b(?:{_VERBS})\b"
    r"|\b(?:liegt|liegen|steht|stehen)\s+(?:jetzt\s+|schon\s+|bereits\s+)?(?:bereit|fertig)\b"
    # „The video is ready“ (R1.03) — „We are ready“ is a person (R2.01)
    r"|(?<!\bwe\s)(?<!\bthey\s)(?<!\byou\s)\b(?:is|are)\s+(?:now\s+|already\s+)?(?:ready|done|finished)\b"
    r"|^\W*(?:erledigt|fertig|geschafft|done)\W*$"
    rf"|\b(?:video|clip|bild|foto|mail|nachricht|datei|serie|folge|post|notiz|termin|playlist)\w*\s+(?:{_VERBS})\b"
    r"|\bexistiert\b"
    # „Hier ist dein Video“, „Hier sind 3 Clips“ (round 32: a number, plurals)
    r"|\b(?:hier\s+(?:ist|sind|hast\s+du)|here\s+(?:is|are))\b[^.!?]{0,40}?"
    r"\b(?:link|video|clip|bild|datei|mail|serie|teil|file)\w*"
    r"|\b(?:liegt|liegen)\s+(?:jetzt\s+|schon\s+|bereits\s+)?(?:auf|in|unter|im)\b",
    re.I,
)
#: the action a claim names → the operations (``domain.<operation>``) that prove it; „fertig“ & co: any
_ACTIONS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = tuple(
    (re.compile(rf"\b(?:{verbs})\b", re.I), ops)
    for verbs, ops in (
        (_SEND, ("send", "reply", "forward", "post", "publish")),
        (_POST, ("plan_clip", "post", "upload", "publish", "schedule", "plan")),
        (_DELETE, ("trash", "delete", "cancel", "remove")),
        (_BUY, ("buy", "order", "purchase")),
        (_OPEN, ("open", "focus", "start", "open_videos")),
        (_SAVE, ("add", "save", "drive_save", "write", "append", "remember", "remind", "timer")),
        (
            _MAKE,
            (
                "short_video",
                "roblox_video",
                "image",
                "video",
                "add",
                "create",
                "write",
                "remember",
                "remind",
                "timer",
                "plan",
                "build",
                "playlist",
                "review_deck",
                "demo",
            ),
        ),  # fmt: skip
    )
)
#: what a claim is about → the tool families whose success may back it
_TOPICS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = tuple(
    (re.compile(p, re.I), tools)
    for p, tools in (
        (r"\b(?:serie|staffel)\b", ("studio.series",)),  # the whole series: its own finish entry (Codex r3)
        (
            r"\b(?:video|videos|clip|clips|short|shorts|film|folge|teil)\b",
            ("studio.short_video", "studio.roblox_video", "studio.video", "studio.open_videos", "content."),
        ),  # an image proves no video
        (r"\b(?:bild|bilder|foto|fotos|grafik)\b", ("studio.image",)),
        (r"\b(?:telegram|nachricht|handy)\b", ("telegram.",)),
        (r"\b(?:e-?mail|mail|mails)\b", ("mail.",)),
        (r"\b(?:notiz|notizen)\b", ("notes.",)),
        (r"\b(?:termin|erinnerung|timer|wecker|kalender)\b", ("calendar.",)),
        (r"\b(?:gemerkt|ged(?:ä|ae)chtnis)\b", ("memory.",)),
        (r"\b(?:musik|song|lied|lautst(?:ä|ae)rke|leiser|lauter|playlist)\b", ("media.", "connector.")),
        (r"\b(?:fenster|vollbild)\b", ("window.",)),
        (r"\b(?:programm|app|seite|webseite|browser)\b", ("apps.", "window.")),
        (r"\b(?:post|posts|youtube|tiktok|instagram)\b", ("social.", "content.")),
        (r"\b(?:auftrag|projekt)\b", ("projects.",)),
        (r"\b(?:datei|dateien|ordner)\b", ("files.", "studio.", "connector.")),
        (r"\b(?:shop|produkt|bestellung)\b", ("shop.",)),
        (r"\b(?:trade|trades|order|position)\b", ("trading.",)),
    )
)
_RECENT = timedelta(minutes=15)
_GONE = (
    "trash",
    "delete",
    "cancel",
    "remove",
)  # a claim naming no object needs a fitting success this recently


def _file_of(link: str) -> str:
    """„…/B.mp4?download=1.“ → „b.mp4“ — the file a link or path names, or „“ (r2 R2.05, r3 R3.05/R3.06)."""
    path = re.split(r"[?#]", link.rstrip(_TRAILING), maxsplit=1)[0].rstrip("/\\")
    name = re.split(r"[\\/]", path)[-1]
    return name.casefold() if re.fullmatch(rf"[^\\/]+\.{_EXT}", name, re.I) else ""


def _norm(link: str) -> str:
    link = link.rstrip(_TRAILING)
    if re.match(r"[A-Za-z]:[\\/]|\\\\", link):  # Windows paths: one separator, case does not matter
        return link.replace("/", "\\").casefold()
    if re.fullmatch(r"[\w.-]+", link):  # a bare host: case does not matter (r3 R3.10)
        return link.casefold()
    return link


#: a bare media/document file name („clip_01_fake.mp4“) — must equal the name of a real result (Codex r3)
_FILENAME = re.compile(rf"(?<![\w.\\/:-])[\w-][\w.-]*\.{_EXT}\b", re.I)


def links_in(text: str) -> set[str]:
    """Every complete link/path in ``text``, normalised for comparison — plus the file names of paths and
    bare file names, so a real clip may be named by its name alone."""
    found = {_norm(m.group(0)) for m in _LINK.finditer(text or "") if m.group(0).rstrip(_TRAILING)}
    # a URL's host is just as real („laut tagesschau.de“ after a result linked www.tagesschau.de/…)
    hosts = {host.casefold().removeprefix("www.") for link in found if (host := _host(link))}
    found |= hosts | {f"www.{host}" for host in hosts}
    last = (re.split(r"[\\/]", link)[-1] for link in found)  # „ace2.0“ in a folder path is no file name
    names = {name.casefold() for name in last if "." in name} | {f for link in found if (f := _file_of(link))}
    bare = {m.group(0).casefold() for m in _FILENAME.finditer(text or "")}
    return found | names | bare


def _host(link: str) -> str:
    if not link.startswith(("http://", "https://")):
        return ""
    try:
        return urlsplit(link).hostname or ""
    except ValueError:  # „https://[::1“ cut at a bracket (r1 R1.19)
        return ""


def without_links(text: str) -> str:
    return _LINK.sub("[Link]", text or "")


def _proven(entry: dict[str, Any]) -> bool:
    """A successful, finished result — an error text or a started job proves nothing (Codex M9a)."""
    if not entry.get("ok") or entry.get("kind") == "gate":
        return False
    return not (entry.get("kind") == "call" and entry.get("tool") in ASYNC_TOOLS)


def ungrounded_links(text: str, log: Any, *, said_by_noah: str) -> list[str]:
    """Links/paths in ``text`` that equal none from Noah's words or a successful logged result. Only the
    complete links stored with an entry count — never one cut out of its shortened text (Codex r2)."""
    known = links_in(said_by_noah)
    newest: list[str] = []
    for entry in log.recent(log.KEEP):  # oldest first
        if _proven(entry) and isinstance(entry.get("links"), list):
            known |= {str(link) for link in entry["links"]}
            # an older entry read the way links are read today: file without query, host (r5 R5.02)
            # each link alone: joined, „c:\exports“ + „z.mp4“ would invent „c:\exports z.mp4“ (r6 R6.01)
            known |= {found for link in entry["links"] for found in links_in(str(link))}
            # the newest proven result decides alone — one without a Windows path vouches for no folder
            newest = [str(link) for link in entry["links"] if re.match(r"[a-z]:\\", str(link))]
    known |= {parent for link in newest for parent in _parents(link)}
    paths = {_norm(m.group(0)).rstrip("\\") for m in _LINK.finditer(text or "")}
    # a grounded path's last part („ace2.0“ of C:\Ace2.0-public) is no separate file name to prove (Codex r1)
    derived = {re.split(r"[\\/]", path)[-1].casefold() for path in paths if path in known}
    return sorted(link for link in links_in(text) if link.rstrip("\\") not in known and link not in derived)


def _parents(path: str) -> set[str]:
    parts = path.rstrip("\\").split("\\")
    return {"\\".join(parts[:i]) for i in range(2, len(parts))}


def _matches(entry: dict[str, Any], families: tuple[str, ...], ops: tuple[str, ...]) -> bool:
    """The entry is about this object and this action (whatever its outcome)."""
    tool = str(entry.get("tool", ""))
    if entry.get("kind") == "gate" or (families and not tool.startswith(families)):
        return False
    return not ops or tool.split(".", 1)[-1] in ops or (entry.get("kind") == "call" and tool in ASYNC_TOOLS)


def _backed(clause: str, log: Any) -> bool:
    """The NEWEST event about this object and action must be a finished success: an old video never backs
    „fertig“ while a new one is still being made, a failure after it cancels it (Codex r2: one instance)."""
    if getattr(log, "gap", False):
        return False  # an entry could not be written: older proof may be outdated (round 32)
    plain = _LINK.sub(" ", clause)  # „…/generated/A.mp4“ names no deed (r5 R5.01) — only the file below
    families = tuple(p for pattern, tools in _TOPICS if pattern.search(plain) for p in tools)
    ops = tuple(op for pattern, names in _ACTIONS if pattern.search(plain) for op in names)
    named = {m.group(0).casefold() for m in _FILENAME.finditer(clause)} | {  # „B.mp4 erstellt“: about B.mp4
        _file_of(m.group(0)) for m in _LINK.finditer(clause) if _file_of(m.group(0))
    }
    today = bool(re.search(r"\b(?:heute|today)\b", clause, re.I))
    now = datetime.now()
    for entry in reversed(log.recent(log.KEEP)):
        if entry.get("broken"):
            return False  # a newer event we cannot read may be the failure (r1 R1.25)
        if not _matches(entry, families, ops):
            continue
        have = {str(link) for link in entry.get("links") or []}
        if named and not named & (have | {_file_of(link) for link in have}):  # also older entries (r4 R4.04)
            if not _proven(entry) and not entry.get("links"):
                return False  # a newer failure that names no file may be about this one (r2 R2.06)
            continue  # another file of the same kind backs nothing (round 32)
        if today and not str(entry.get("ts", "")).startswith(now.date().isoformat()):
            return False  # „heute erstellt“: yesterday's video proves nothing (round 32)
        if not ops and str(entry.get("tool", "")).split(".", 1)[-1] in _GONE:
            return False  # „die Notiz existiert“ after deleting it (round 32)
        if not families:  # no object named: only a fitting success from the last minutes counts
            try:
                if now - datetime.fromisoformat(str(entry.get("ts"))) > _RECENT:
                    return False
            except ValueError:
                return False
        return _proven(entry)
    return False


#: clause borders inside one sentence: a negated or asked part never covers an affirmative one (Codex r2)
_CLAUSE = re.compile(r"[,;:–—]|\b(?:aber|und|sondern|doch|dann|danach|außerdem)\b", re.I)


_QUESTION = re.compile(
    r"\W*(?:hast|hat|habe|haben|ist|sind|war|wurde|soll|sollen|kann|kannst|willst|möchtest|moechtest|darf|"
    r"was|wie|wo|wann|warum|wieso|welche\w*|wer|wem|wen|ob)\b",
    re.I,
)
_TAG_QUESTION = re.compile(r"[,\s]*(?:oder|nicht|ne|ja|gell|stimmt'?s?)\s*\?\s*$", re.I)


_FILL = r"(?:heute|ich|hab|habe|bisher|schon|bereits|jetzt|so|nur|noch)"
_SUMMARY = re.compile(
    rf"\W*(?:{_FILL}\s+)*"
    r"(?:(?:ein\s+paar|eine|zwei|drei|vier|f(?:ü|ue)nf|mehrere|einige|viele)\s+)?"
    r"(?:sachen?|dinge?|punkte?|aufgaben?|einiges|folgendes|vieles|nicht\s+viel)\s+"
    rf"(?:{_FILL}\s+){{0,2}}(?:gemacht|erledigt|geschafft)\W*",
    re.I,
)  # Codex r1/r2: the WHOLE clause must be the summary — „zwei Videos über diese Dinge gemacht“ is a claim


def _claims(sentence: str) -> list[str]:
    text = (sentence or "").strip().replace("\u2019", "'")  # „haven’t“ = „haven't“ (r2 R2.03)
    if not text:
        return []
    # a real question starts like one („Hast du …?“); „Das Video ist fertig, oder?“ is a claim (Codex r3) —
    # but „Hast du das Video gesehen, das ich erstellt habe?“ still claims the part with „ich“ (round 32)
    question = text.endswith("?") and bool(_QUESTION.match(text))
    intro = text.rstrip().endswith(":")  # „Heute habe ich zwei Sachen gemacht:“ — a list follows
    text = _TAG_QUESTION.sub("", text)
    # a link's own colons („https:“, „C:“) never split a clause from its file (r3 R3.04)
    tokens: list[str] = []

    def keep(m: re.Match[str]) -> str:
        tokens.append(m.group(0))
        return f"\u2063{len(tokens) - 1}\u2063"

    masked = _LINK.sub(
        keep, text
    )  # a path's own „und“ or „:“ never splits it from its claim (r4 R4.02/R4.03)
    clauses = []
    for part in (c.strip() for c in _CLAUSE.split(masked) if c and c.strip()):
        whole = re.sub("\u2063(\\d+)\u2063", lambda m: tokens[int(m.group(1))], part)
        if clauses and re.fullmatch("\\W*\u2063\\d+\u2063\\W*", part):
            clauses[-1] = f"{clauses[-1]} {whole}"  # only a link: it names what the clause before made
        else:
            clauses.append(whole)
    clauses = clauses or [text]
    aux = bool(_AUX.search(text))
    first = bool(_FIRST.search(text))  # only real deeds, never „ich bin bereit“
    today = _TODAY.search(text)  # „Heute habe ich … erstellt und … geschickt“: both today (r1 R1.12)

    def claim(c: str) -> bool:
        carried = (aux and _ACTION_VERB.search(c)) or (first and _DEED_VERB.search(c))
        return bool(_CLAIM.search(c) or carried) and not _NEGATION.search(c) and not _UNREAL.search(c)

    found: list[str] = []
    topic = ""  # the object of the last clause that named one: „das Video erstellt und gelöscht“ (round 32)
    actor = False
    mine = False  # in a question: from the first clause with „ich“ on, the parts are claims (r1 R1.05)
    for i, c in enumerate(clauses):
        named = " ".join(m.group(0) for p, _ in _TOPICS for m in p.finditer(c))
        mine = mine or (i > 0 and bool(_FIRST.search(c)))
        is_claim = claim(c) and not (question and (i == 0 or not mine))
        if is_claim and not _summary(c, clauses[i + 1 :], claim, intro):
            whole = c if named or not topic else f"{topic} {c}"
            own_time = _TODAY.search(whole) or _OTHER_TIME.search(whole)  # „… und gestern …“ (r2 R2.07)
            whole = whole if not today or own_time else f"heute {whole}"
            # Ace stays the actor of a coordinated predicate with no subject of its own (r2 R2.12)
            actor = _acts(c, actor)
            found.append(f"ich {whole}" if actor and not _ACTOR.search(whole) else whole)
        else:
            actor = _acts(c, actor)
        topic = named or topic
    return found


def _acts(clause: str, before: bool) -> bool:
    """Is Ace the actor of this clause? Named (ich/wir …), or carried on — until another subject starts it
    („… und er schickte …“, r3 R3.11); his own repeated „habe“ keeps it (R3.12)."""
    if _ACTOR.search(clause):
        return True
    if not before or (_OTHER_SUBJECT.match(clause) and (_AUX.search(clause) or _PAST.search(clause))):
        return False  # „… und er schickte …“ — „und sie gelöscht“ keeps Ace (r4 R4.01)
    return not _AUX.search(clause) or bool(_OWN_AUX.match(clause))


_OTHER_SUBJECT = re.compile(r"\W*(?:er|sie|es|man|he|she|they|it)\b", re.I)
#: finite simple-past deeds — a new subject needs a verb of its own
_PAST = re.compile(
    r"\b(?:schickte|sendete|verschickte|erstellte|generierte|renderte|produzierte|baute|speicherte|notierte"
    r"|(?:ö|oe)ffnete|startete|postete|l(?:ö|oe)schte|kaufte|bestellte|bezahlte|sent|created|made|deleted)\b",
    re.I,
)
_OWN_AUX = re.compile(r"\W*(?:habe|hab)\b", re.I)
_TODAY = re.compile(r"\b(?:heute|today)\b", re.I)
_OTHER_TIME = re.compile(
    r"\b(?:gestern|vorgestern|morgen|vorhin|yesterday|tomorrow|last\s+(?:week|month|night)"
    r"|letzte[nrs]?\s+(?:woche|monat|jahr|nacht|mal)|vor\s+\w+\s+(?:tag|tagen|wochen?|monaten?|stunden?)"
    r"|am\s+(?:montag|dienstag|mittwoch|donnerstag|freitag|samstag|sonntag)|\d{1,2}\.\d{1,2}\.)",
    re.I,
)  # „die letzte Notiz“ is an object, not a time (r3 R3.09)


#: „hätte … geschickt“, „würde … erstellen“: a deed that did not happen is no claim (r2 R2.02)
_UNREAL = re.compile(r"\b(?:h(?:ä|ae)tte\w*|w(?:ü|ue)rde\w*|k(?:ö|oe)nnte\w*|would|could|might)\b", re.I)
_COUNTED = re.compile(r"\b(?:\d+|zwei|drei|vier|f(?:ü|ue)nf|sechs|sieben|acht|neun|zehn)\b", re.I)
_FIRST = re.compile(r"\b(?:ich|wir|i|we)\b", re.I)


_AUX = re.compile(r"\b(?:habe|hab|hat|haben|hast|ist|sind|wurde|wurden|war|waren)\b", re.I)
_ACTION_VERB = re.compile(rf"\b(?:{_VERBS})\b", re.I)
_DEED_VERB = re.compile(rf"\b(?:{_DEEDS})\b", re.I)


def _summary(clause: str, rest: list[str], claim: Callable[[str], bool], intro: bool = False) -> bool:
    """The intro of a summary („Heute habe ich zwei Sachen gemacht:“) is free only when everything after it
    that names a made object (video, mail, note …) is checked as a claim by itself — a bare list
    („Folgendes gemacht: die Wetter-Suche, zwei Videos“) keeps the intro's claim (Codex r3 + 22.11. r2)."""
    if not _SUMMARY.fullmatch(clause) or not (rest or intro or not _COUNTED.search(clause)):
        return (
            False  # „drei Aufgaben erledigt.“ with no list after it claims a count (round 32); „einiges“ not
        )
    return all(claim(c) for c in rest if any(p.search(c) for p, _ in _TOPICS))


def is_claim(sentence: str) -> bool:
    return bool(_claims(sentence))


def check(
    sentence: str, log: Any, *, said_by_noah: str, actor_only: bool = False, links: bool = True
) -> str | None:
    """None = the sentence may be said or sent; otherwise the honest sentence to say instead. Every claimed
    action needs its own proof („erstellt und geschickt“ = two).

    ``actor_only``: only claims about Ace's own deeds (ich/wir/dir/dein …) — a web answer or the server's
    model states facts about others („Apple hat ein iPhone veröffentlicht“, r1 R1.21). ``links=False``: the
    text's links come from a real search the caller cannot itemise (the server's research)."""
    if links and ungrounded_links(sentence, log, said_by_noah=said_by_noah):
        return HONEST
    # a message of several sentences: each one checked by itself, never one proof for all (round 32)
    kept = _ABBREV.sub(lambda m: m.group(0).replace(".", "\u00b7"), sentence or "")  # „bspw.“ (r2 R2.04)
    parts = [p.replace("\u00b7", ".") for p in _SENTENCE.split(kept) if p.strip()]
    claims = [clause for part in parts for clause in _claims(part)]
    if actor_only:
        claims = [c for c in claims if _ACTOR.search(c)]
    if any(not _backed(clause, log) for clause in claims):
        return HONEST
    return None


#: a sentence ends after a word of 2+ letters — „z. B.“ never splits a sentence in two (r1 R1.07)
_ABBREV = re.compile(
    r"\b(?:bspw|bzw|usw|evtl|ggf|inkl|exkl|ca|vgl|etc|sog|ggü|z\.\s?b|d\.\s?h|u\.\s?a|o\.\s?ä|e\.\s?g|i\.\s?e)\.(?!\w)",
    re.I,
)
_SENTENCE = re.compile(r"(?<=\w\w[.!?…])\s+|(?<=[!?…])\s+")
_ACTOR = re.compile(r"\b(?:ich|wir|i|i've|we|we've)\b|^\W*(?:hier|here)\b", re.I)
