"""Whisper noise filter (port of Ace 1 ``audio/stt.py``): drop what Whisper invents from silence.

Whisper was trained on subtitled video, so near-silence and room noise come back as "Untertitel im
Auftrag des ZDF" or "Vielen Dank." — with high confidence. Long unclear audio can also lock it into
a repetition loop ("tschüüüüüü…"). Neither may ever reach the reflex router or the brain.
"""

from __future__ import annotations

import zlib
from collections import Counter

MIN_CHARS = 2
#: Whole transcripts (lower case, outer punctuation stripped) Whisper produces from silence/noise.
#: Ace 1 also listed "das war's"; here only the bare phrase is noise — "danke, das war's" ends a
#: conversation and must pass.
HALLUCINATIONS = frozenset(
    {
        "untertitel im auftrag des zdf", "untertitel von stephanie geiges", "untertitelung des zdf",
        "mhm", "hm", "hmm", "mh", "mhmh",  # Ace's own „mhm“ (backchannel) must never become a sentence
        "vielen dank", "danke", "untertitel der amara.org-community", "thank you", "you", "bye",
        "amara.org", "copyright wdr", "das war's", "tschüss", "tschuess", "untertitel", "musik",
        "applaus", "der ton ist aus", "abonniert den kanal", "bis zum nächsten mal", "bis zum naechsten mal",
    }
)  # fmt: skip
#: Normal German compresses by 1.5–2.5, a loop by 10+.
MAX_COMPRESSION = 4.0
LOOP_CHECK_FROM_CHARS = 60


def is_loop(text: str) -> bool:
    if len(text) < LOOP_CHECK_FROM_CHARS:
        return False
    raw = text.encode("utf-8")
    if len(raw) / max(1, len(zlib.compress(raw, 9))) > MAX_COMPRESSION:
        return True
    words = text.lower().split()
    return len(words) >= 12 and Counter(words).most_common(1)[0][1] / len(words) > 0.5


def is_noise(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < MIN_CHARS:
        return True
    if stripped.lower().strip(" .!?,…") in HALLUCINATIONS:
        return True
    return is_loop(stripped)
