"""Canonical JSON and hashes, bit-identical with ``ts/src/canonical.ts`` (RFC 8785 / JCS subset).

Used for the audit hash chain (``Event.hash``) and for binding approvals to exact arguments
(``ApprovalRequest.canonical_args_hash``). Rules: object keys sorted by UTF-16 code units, no
whitespace, strings escaped like JS ``JSON.stringify``, numbers formatted like ES
``Number.prototype.toString``. Values JS cannot represent exactly (non-finite numbers, integers
beyond 2**53-1, lone surrogates) are rejected on both sides instead of hashed differently.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Any

MAX_SAFE_INTEGER = 2**53 - 1


class CanonicalError(ValueError):
    pass


class ChainError(ValueError):
    pass


def canonical_json(value: Any) -> str:
    return _encode(value)


def _encode(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        if abs(value) > MAX_SAFE_INTEGER:
            raise CanonicalError(f"integer outside the JS safe range: {value}")
        return str(value)
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, Mapping):
        keys = list(value)
        if not all(isinstance(k, str) for k in keys):
            raise CanonicalError("object keys must be strings")
        encoded = {k: _string(k) for k in keys}
        ordered = sorted(keys, key=lambda k: k.encode("utf-16-be"))
        return "{" + ",".join(f"{encoded[k]}:{_encode(value[k])}" for k in ordered) + "}"
    if isinstance(value, list | tuple):
        return "[" + ",".join(_encode(item) for item in value) + "]"
    raise CanonicalError(f"not JSON-serialisable: {type(value).__name__}")


def _string(text: str) -> str:
    if any(0xD800 <= ord(char) <= 0xDFFF for char in text):
        raise CanonicalError("lone surrogate in string")
    return json.dumps(text, ensure_ascii=False)


def _number(value: float) -> str:
    """ES Number::toString for a finite double (what JSON.stringify emits)."""
    if not math.isfinite(value):
        raise CanonicalError("non-finite number")
    if value == 0:
        return "0"  # also -0.0, like JS
    if value.is_integer():
        if abs(value) > MAX_SAFE_INTEGER:
            raise CanonicalError(f"integer outside the JS safe range: {value}")
        return str(int(value))
    sign = "-" if value < 0 else ""
    mantissa, _, exponent = repr(abs(value)).partition("e")  # repr = shortest round-trip digits, like JS
    int_part, _, frac_part = mantissa.partition(".")
    all_digits = int_part + frac_part
    stripped = all_digits.lstrip("0")
    point = len(int_part) + (int(exponent) if exponent else 0) - (len(all_digits) - len(stripped))
    digits = stripped.rstrip("0")
    k, n = len(digits), point
    if 0 < n <= 21:
        body = digits[:n] + "." + digits[n:] if k > n else digits + "0" * (n - k)
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        body = digits[0] + ("." + digits[1:] if k > 1 else "") + ("e+" if e >= 0 else "e-") + str(abs(e))
    return sign + body


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def event_hash(event: Mapping[str, Any]) -> str:
    """``Event.hash``: sha256 of the canonical event without its own ``hash`` field."""
    return sha256_hex(canonical_json({k: v for k, v in event.items() if k != "hash"}))


def args_hash(tool: str, target: str, args: Mapping[str, Any]) -> str:
    """``ApprovalRequest.canonical_args_hash``: binds an approval to one exact call."""
    return sha256_hex(canonical_json({"args": args, "target": target, "tool": tool}))


def verify_chain(events: Sequence[Mapping[str, Any]], anchor_hash: str | None = None) -> None:
    """Raise ``ChainError`` unless ``events`` form an intact, gap-free segment of one chain.

    ``anchor_hash`` is the already-trusted hash preceding the segment (None for a segment that
    starts at the genesis event).
    """
    previous: Mapping[str, Any] | None = None
    for event in events:
        where = f"event {event.get('id')!r}"
        if event.get("hash") != event_hash(event):
            raise ChainError(f"{where}: hash does not match its content")
        if previous is None:
            if event.get("index") == 0:
                if anchor_hash is not None:  # after a trusted anchor a new genesis is a reset (Codex 33.07)
                    raise ChainError(f"{where}: genesis event after a trusted anchor")
                if event.get("prev_hash") is not None:
                    raise ChainError(f"{where}: genesis event must have prev_hash null")
            elif event.get("prev_hash") is None or event.get("prev_hash") != anchor_hash:
                raise ChainError(f"{where}: segment does not continue the trusted anchor")
        else:
            if event.get("chain") != previous.get("chain"):
                raise ChainError(f"{where}: belongs to another chain")
            if event.get("index") != previous["index"] + 1:
                raise ChainError(f"{where}: index gap or reordering")
            if event.get("prev_hash") != previous["hash"]:
                raise ChainError(f"{where}: prev_hash does not link to the previous event")
        previous = event
