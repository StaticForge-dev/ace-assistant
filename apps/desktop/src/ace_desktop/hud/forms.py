"""Form windows (PLAN §6 window type ``form``): the desktop describes the fields, the HUD sends values back.

The HUD never decides what a form means. The desktop remembers the definition of every form window it sent —
also from live updates — (``FormSpecs.remember``) and accepts a submission only when it comes with THAT
form's submit button and fits exactly: known field keys, the right type, within the field's length, a select
value from its own options, every required field present, all texts together within ``MAX_TOTAL``. A
malformed definition accepts nothing. There is no password field kind — Ace never asks for one (CLAUDE.md
hard rules).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

FIELD_KINDS = ("text", "textarea", "number", "checkbox", "select")
MAX_FIELDS = 20
MAX_TEXT = 4000
MAX_TOTAL = 10_000  # all texts of one submission together (the HUD main process checks the same)
MAX_NUMBER = 1e15  # beyond this a number is no input
DEFAULT_MAX = {"text": 200, "textarea": 2000}
KEY = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


@dataclass(frozen=True)
class Field:
    key: str
    kind: str
    max_length: int
    required: bool
    options: frozenset[str]


@dataclass(frozen=True)
class Form:
    submit: str
    fields: dict[str, Field]


def field(
    key: str,
    label: str,
    kind: str = "text",
    *,
    value: Any = None,
    max_length: int | None = None,
    required: bool = False,
    options: list[tuple[str, str]] | None = None,
    hint: str | None = None,
) -> dict[str, Any]:
    """One field of a form window's ``data.fields`` (what the HUD renders)."""
    if not KEY.fullmatch(key) or kind not in FIELD_KINDS:
        raise ValueError(f"ungültiges Formularfeld {key!r}/{kind!r}")
    out: dict[str, Any] = {"key": key, "label": label[:80], "kind": kind}
    if value is not None:
        out["value"] = value
    if kind in ("text", "textarea"):
        out["max_length"] = min(max_length or DEFAULT_MAX[kind], MAX_TEXT)
    if required:
        out["required"] = True
    if options is not None:
        out["options"] = [{"value": v[:80], "label": text[:80]} for v, text in options[:30]]
    if hint:
        out["hint"] = hint[:200]
    return out


def _definition(payload: dict[str, Any]) -> Form | None:
    """A form definition the desktop sent, checked as strictly as the HUD checks it — or None."""
    data = payload.get("data")
    if payload.get("type") != "form" or not isinstance(data, dict):
        return None
    submit, raw_fields = data.get("submit"), data.get("fields")
    raw_actions = payload.get("actions")
    if not isinstance(raw_actions, list):
        return None
    actions = {a.get("id") for a in raw_actions if isinstance(a, dict) and isinstance(a.get("id"), str)}
    if not isinstance(submit, str) or submit not in actions or not isinstance(raw_fields, list):
        return None
    if not 1 <= len(raw_fields) <= MAX_FIELDS:
        return None
    fields: dict[str, Field] = {}
    for raw in raw_fields:
        if not isinstance(raw, dict):
            return None
        key, kind = raw.get("key"), raw.get("kind")
        if not isinstance(key, str) or not KEY.fullmatch(key) or key in fields or kind not in FIELD_KINDS:
            return None
        options = raw.get("options")
        if kind == "select":
            if not isinstance(options, list) or not 1 <= len(options) <= 30:
                return None
            if not all(isinstance(o, dict) and isinstance(o.get("value"), str) for o in options):
                return None  # never stringify: the HUD takes only text values (Codex)
        elif "options" in raw:
            return None
        is_text = kind in ("text", "textarea")
        max_length = raw.get("max_length", DEFAULT_MAX.get(str(kind), 0))
        if is_text and (
            isinstance(max_length, bool) or not isinstance(max_length, int) or not 1 <= max_length <= MAX_TEXT
        ):
            return None
        if not is_text and "max_length" in raw:
            return None
        if "required" in raw and not isinstance(raw["required"], bool):
            return None
        fields[key] = Field(
            key,
            str(kind),
            int(max_length) if is_text else 0,
            raw.get("required") is True,
            frozenset(o["value"] for o in options) if kind == "select" else frozenset(),
        )
    return Form(submit, fields)


def _fits(spec: Field, value: Any) -> bool:
    if spec.kind in ("text", "textarea"):
        return isinstance(value, str) and len(value) <= spec.max_length
    if spec.kind == "select":
        return isinstance(value, str) and value in spec.options
    if spec.kind == "checkbox":
        return isinstance(value, bool)
    if spec.kind == "number":
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        if isinstance(value, int):  # never float() a huge int (OverflowError, Codex)
            return abs(value) <= MAX_NUMBER
        return math.isfinite(value) and abs(value) <= MAX_NUMBER
    return False  # an unknown kind accepts nothing


class FormSpecs:
    """Window id → the definition of the form the desktop put on that window last time."""

    def __init__(self) -> None:
        self._specs: dict[str, Form] = {}

    def remember(self, payload: dict[str, Any]) -> None:
        """Every window (and every live update) the desktop sends: a form's definition replaces the last one
        of that window; anything malformed or no form any more → no values accepted at all."""
        window_id = payload.get("id")
        if isinstance(window_id, str):
            self._specs.pop(window_id, None)
            form = _definition(payload)
            if form is not None:
                self._specs[window_id] = form

    def check(self, window_id: str, action_id: str, values: Any) -> dict[str, Any] | None:
        """The values, if they come with THE form's submit button and fit it exactly — else None."""
        form = self._specs.get(window_id)
        if form is None or action_id != form.submit:
            return None
        if not isinstance(values, dict) or len(values) > MAX_FIELDS:
            return None
        if sum(len(v) for v in values.values() if isinstance(v, str)) > MAX_TOTAL:
            return None
        clean: dict[str, Any] = {}
        for key, value in values.items():
            spec = form.fields.get(key) if isinstance(key, str) else None
            if spec is None or not _fits(spec, value):
                return None
            clean[key] = value
        for key, spec in form.fields.items():
            if spec.required and (key not in clean or clean[key] in ("", None)):
                return None
        return clean
