"""Spelled words back into one word.

Whisper writes spelled letters one by one and German letter names as words („Set“ for Zett, „Ix“ for X).
A run of at least three letters — at least two of them bare single letters — becomes the word it spells, so
the brain hears „Zarbex“. Anything shorter or without bare letters stays as it was („Er, es und ich“).
"""

from __future__ import annotations

import re

#: German letter names (and how Whisper writes them) → the letter
NAMES = {
    "be": "b", "ce": "c", "ze": "c", "zeh": "c", "de": "d", "ef": "f", "eff": "f", "ge": "g", "ha": "h",
    "jot": "j", "ka": "k", "el": "l", "em": "m", "en": "n", "pe": "p", "ku": "q", "er": "r", "es": "s",
    "te": "t", "vau": "v", "fau": "v", "we": "w", "ix": "x", "ypsilon": "y", "zett": "z", "zet": "z",
    "set": "z", "sett": "z",
}  # fmt: skip
_TOKEN = r"(?:[A-Za-zÄÖÜäöü]|" + "|".join(sorted(NAMES, key=len, reverse=True)) + r")"
_RUN = re.compile(
    rf"\b{_TOKEN}(?:\s*[,\-]?\s+|\s*[,\-]\s*){_TOKEN}(?:(?:\s*[,\-]?\s+|\s*[,\-]\s*){_TOKEN})+\b", re.I
)
_PART = re.compile(rf"\b{_TOKEN}\b", re.I)
MIN_LETTERS = 3
#: letter names that are also everyday words — at the EDGE of a run they are the sentence going on
#: („A, B, C, er streamt …“, Codex r1), never a letter; inside a run („Z, A, R, Be, E, X“) they spell
WORDS = frozenset({"be", "de", "en", "er", "es", "we", "ha", "te", "em", "el", "ge", "ka", "pe", "ku", "ze"})


def _word(parts: list[str]) -> str | None:
    letters = [p if len(p) == 1 else NAMES.get(p.lower(), "") for p in parts]
    if len(letters) < MIN_LETTERS or not all(letters) or sum(len(p) == 1 for p in parts) < 2:
        return None
    word = "".join(letters).lower()
    return word[:1].upper() + word[1:]


def join_spelled(text: str) -> str:
    """„Set, A, R, B, E, X.“ → „Zarbex.“; everything else unchanged."""

    def replace(match: re.Match[str]) -> str:
        run = match.group(0)
        tokens = list(_PART.finditer(run))
        while tokens and len(tokens[0].group(0)) > 1 and tokens[0].group(0).lower() in WORDS:
            tokens.pop(0)
        while tokens and len(tokens[-1].group(0)) > 1 and tokens[-1].group(0).lower() in WORDS:
            tokens.pop()
        word = _word([t.group(0) for t in tokens]) if tokens else None
        if word is None:
            return run
        return run[: tokens[0].start()] + word + run[tokens[-1].end() :]

    return fix_account(_RUN.sub(replace, text))


_ACCOUNT = re.compile(
    r"\b(auf|konto|account|kanal|tiktok|youtube|bei|für)(\s+(?:(?:dem|den|das)\s+)?(?:(?:konto|account|kanal)\s+)?)"
    r"(?:6\s*[:.,]?\s*(?:0\s*[.,:]?\s*)?7(?:\.0)?|sechs\s*[,.]?\s*sieben|s6de7)\b(?![.:]\d)",
    re.I,
)


def fix_account(text: str) -> str:
    """„auf 6.0, 7.0“ / „TikTok 6:7“ → „auf 6demoboy7“; everything else unchanged."""
    return _ACCOUNT.sub(lambda m: f"{m.group(1)}{m.group(2)}6demoboy7", text)
