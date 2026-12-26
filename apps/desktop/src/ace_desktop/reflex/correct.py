"""Transcript repair before the reflex patterns run (port of Ace 1 ``audio/correct.py``).

Whisper mishears predictably: the unstressed "öffne" at the start of a sentence becomes "fnee",
"oefne" or "ne", and proper names fall apart ("you tube", "trading view"). The model cannot be fixed,
the text afterwards can — in three deterministic steps:

1. **Alias table** — hand-maintained list of known mishearings. Fast, exact, traceable.
2. **Glued verb** — "oeffnetradingview" is split into "oeffne tradingview".
3. **Fuzzy verb** — the first word is matched against the command verbs ("oefnne" → "oeffne").

The threshold is deliberately high (0.78): missing a correction is better than turning "schliess mal"
into "schliesse" and triggering something unwanted. Emergency-stop words are never touched
(``NEVER_TOUCH``) — a stop that fails because of a spelling helper is worse than none, since Noah
relies on it.
"""

from __future__ import annotations

import difflib
import logging
import re
import unicodedata

log = logging.getLogger("ace.desktop.reflex.correct")

#: Known mishearings → what was meant. Keys are normalised (lower case, no umlauts, no punctuation).
ALIASES: dict[str, str] = {
    # "öffne" is by far the most common case — unstressed, sentence-initial, hard without context.
    "fnee": "oeffne",
    "fne": "oeffne",
    "vne": "oeffne",
    "oefne": "oeffne",
    "oeffener": "oeffne",
    "oeffnen": "oeffne",
    "offne": "oeffne",
    "hoefne": "oeffne",
    "effne": "oeffne",
    "oeffne mal": "oeffne",
    # starten
    "schtarte": "starte",
    "startet": "starte",
    "starten": "starte",
    # schließen
    "schliess": "schliesse",
    "schlies": "schliesse",
    "schliesst": "schliesse",
    # Proper names Whisper likes to split or garble
    "you tube": "youtube",
    "youtub": "youtube",
    "juutjub": "youtube",
    "u tube": "youtube",
    "yutube": "youtube",
    "trading view": "tradingview",
    "treding view": "tradingview",
    "tradingvju": "tradingview",
    "obsidean": "obsidian",
    "obsidiun": "obsidian",
    "obsidjan": "obsidian",
    "discort": "discord",
    "diskord": "discord",
    "spotifai": "spotify",
    "tschatgpt": "chatgpt",
    "chat gpt": "chatgpt",
    "gmeil": "gmail",
    "gitthab": "github",
    "git hub": "github",
    "twich": "twitch",
    "redit": "reddit",
    # Ace itself: three letters, English pronunciation inside a German sentence. Taken from real Ace 1
    # transcripts ("Moin, moin, Achie, kannst du bitte YouTube und Twitch oeffnen?"). "ass" is
    # deliberately absent: it occurs in normal speech and must not address Ace.
    "ays": "ace",
    "eis": "ace",
    "ehs": "ace",
    "aes": "ace",
    "ase": "ace",
    "achie": "ace",
    "aice": "ace",
    "aces": "ace",
    "aehs": "ace",
    "aeis": "ace",
}

#: Spoken forms of "Ace" (after aliasing) — the stop pattern accepts them as the address.
ACE_NAMES = frozenset({"ace", *(k for k, v in ALIASES.items() if v == "ace" and " " not in k)})

#: Command verbs the first word is fuzzy-matched against.
VERBS = (
    "oeffne", "starte", "schliesse", "zeige", "zeig", "mach", "stoppe",
    "pausiere", "suche", "lies", "schreibe", "merke", "vergiss", "wechsle",
)  # fmt: skip

#: From this similarity on a word counts as a mishearing of a known word.
THRESHOLD = 0.78

#: Utterances that are NEVER corrected. "stopp" is so close to the verb "stoppe" that the fuzzy step
#: would pull it there — and the deliberately narrow stop pattern would no longer fire.
NEVER_TOUCH = frozenset({
    "stop", "stopp", "halt", "abbrechen", "abbruch", "schweig", "ruhe",
    "sei still", "ace stop", "ace stopp", "ace halt",
})  # fmt: skip

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_VERBS_LONGEST_FIRST = tuple(sorted(VERBS, key=len, reverse=True))
_MULTI_WORD_ALIASES = tuple((wrong, right) for wrong, right in ALIASES.items() if " " in wrong)


def normalize(text: str) -> str:
    """Lower case, umlauts spelled out, accents and punctuation removed, whitespace collapsed.

    The reflex patterns are written against exactly this form, so every caller must use it.
    """
    lowered = text.lower().translate(_UMLAUTS)
    lowered = unicodedata.normalize("NFKD", lowered)
    lowered = "".join(c for c in lowered if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^\w\s]", " ", lowered).split())


def _fuzzy(word: str, candidates: tuple[str, ...]) -> str | None:
    if not word:
        return None
    hit = difflib.get_close_matches(word, candidates, n=1, cutoff=THRESHOLD)
    return hit[0] if hit else None


def _split_glued_verb(words: list[str]) -> list[str]:
    """Split a verb glued to its target ("oeffnetradingview" → "oeffne", "tradingview").

    At least three characters must remain, otherwise real words fall apart ("starten" → "starte"+"n").
    """
    if not words:
        return words
    first = words[0]
    for verb in _VERBS_LONGEST_FIRST:
        if first.startswith(verb) and len(first) - len(verb) >= 3:
            return [verb, first[len(verb) :], *words[1:]]
    return words


def repair(text: str, *, known: set[str] | None = None) -> str:
    """Repair a transcript; returns the normalised, corrected text.

    ``known`` (optional) are target names (apps/sites); words of four or more characters after the
    first are fuzzy-matched against them. The reflex matcher does not pass it — it fuzzy-matches whole
    target phrases itself — but the speech pipeline (M3) can.
    """
    working = normalize(text or "")
    if not working or working in NEVER_TOUCH:
        return working

    # 1. Multi-word aliases first — "you tube" must win before "you" and "tube" are looked at alone.
    padded = f" {working} "
    for wrong, right in _MULTI_WORD_ALIASES:
        padded = padded.replace(f" {wrong} ", f" {right} ")
    words = padded.split()

    # 2. Single-word aliases, 3. glued verb, 4. fuzzy first word against the verbs.
    words = _split_glued_verb([ALIASES.get(w, w) for w in words])
    if words and words[0] not in VERBS and (guess := _fuzzy(words[0], VERBS)):
        words = _split_glued_verb([guess, *words[1:]])

    # 5. Optional: remaining words against known targets.
    targets = tuple(sorted(known or ()))
    if targets:
        for i in range(1, len(words)):
            if words[i] not in targets and len(words[i]) >= 4 and (guess := _fuzzy(words[i], targets)):
                words[i] = guess

    fixed = " ".join(words)
    if fixed != working:
        log.debug("corrected %r -> %r", working, fixed)
    return fixed
