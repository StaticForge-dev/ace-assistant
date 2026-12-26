"""Masking of secrets in any text before it is stored, hashed or shown (audit, errors, HUD).

Two layers: exact known secret values (from the credential store / .env) and token shapes, so a
secret that slips into an ordinary field such as ``text`` or an exception message is still masked.
Callers must redact *before* truncating, so a secret cut at a length limit is never stored in part.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

MASK = "***"
# Shorter values are not secrets (and masking them would shred ordinary text).
MIN_SECRET_LENGTH = 4
TOKEN_SHAPES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}"),  # Telegram bot token
    re.compile(r"\bBearer\s+\S{8,}", re.I),
    re.compile(r"\b(?:sk|gsk|ghp|gho|github_pat|glpat|shpat|shpca|shpss|AIza|xox[abp])[-_A-Za-z0-9]{10,}"),
    re.compile(r"\b[A-Za-z0-9+_=-]{32,}"),  # long opaque blobs (API keys, session tokens)
)


def redact_text(text: str, secret_values: Iterable[str] = ()) -> str:
    # Longest first, so a secret that contains another one is masked as a whole.
    for value in sorted(
        {v for v in secret_values if v and len(v) >= MIN_SECRET_LENGTH}, key=len, reverse=True
    ):
        text = text.replace(value, MASK)
    for shape in TOKEN_SHAPES:
        text = shape.sub(MASK, text)
    return text


def redact_reference(text: str, secret_values: Iterable[str] = ()) -> str:
    """For provenance refs (ids, paths, URLs): known secret values and named token shapes only — the
    generic "long blob" shape would also mask the content hashes those refs are bound to."""
    for value in sorted(
        {v for v in secret_values if v and len(v) >= MIN_SECRET_LENGTH}, key=len, reverse=True
    ):
        text = text.replace(value, MASK)
    for shape in TOKEN_SHAPES[:-1]:
        text = shape.sub(MASK, text)
    return text
