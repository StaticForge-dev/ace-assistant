"""Parsing and dumping in the wire format, identical to the TypeScript side."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any, NoReturn

from pydantic import BaseModel

from .models import Envelope, EnvelopeAdapter


def utc_now() -> str:
    """Current UTC time in the wire format (ISO-8601, milliseconds, ``Z``), same as JS ``toISOString()``."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


#: the integers both runtimes hold exactly (JS Number); beyond it TypeScript rounds silently (Codex 33.08)
MAX_SAFE_INT = 2**53 - 1


def _js_number(text: str) -> int | float:
    # JSON.parse cannot tell 1.0 from 1, so neither may we: integral numbers become ints.
    value = float(text)
    if math.isinf(value):  # „1e400“ = Infinity in JS, which no JSON can carry back (33.08)
        raise ValueError("Zahl zu groß")
    return _js_int(str(int(value))) if value.is_integer() else value


def _js_int(text: str) -> int:
    value = int(text)
    if abs(value) > MAX_SAFE_INT:
        raise ValueError("Ganzzahl außerhalb des sicheren Bereichs")
    return value


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant {name}")


def parse_envelope(raw: str | bytes) -> Envelope:
    """Validate one JSON envelope exactly like zod does after ``JSON.parse``.

    Raises ``ValueError`` (``pydantic.ValidationError`` for schema violations) on any deviation.
    """
    try:
        data = json.loads(raw, parse_float=_js_number, parse_int=_js_int, parse_constant=_reject_constant)
    except RecursionError:  # deep nesting must close the session, never escape as a crash (Codex 33.06)
        raise ValueError("JSON zu tief verschachtelt") from None
    return EnvelopeAdapter.validate_python(data, strict=True)


def dump(model: BaseModel) -> dict[str, Any]:
    """Wire representation: fields that were never set are omitted, explicit nulls stay."""
    return model.model_dump(mode="json", exclude_unset=True)


def dump_json(model: BaseModel) -> str:
    return json.dumps(dump(model), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
