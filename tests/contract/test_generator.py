"""The generator refuses schema constructs it cannot translate identically to both languages."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "generate", Path(__file__).resolve().parents[2] / "packages" / "protocol" / "gen" / "generate.py"
)
assert _SPEC and _SPEC.loader
generate = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(generate)


def _schema(defs: dict) -> dict:
    return {"x-protocol-version": "1.0.0", "$defs": defs}


def _obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "additionalProperties": False, "properties": props, "required": required or []}


def test_forward_reference_is_rejected() -> None:
    schema = _schema({"A": _obj({"b": {"$ref": "#/$defs/B"}}), "B": {"type": "string"}})
    with pytest.raises(generate.SchemaError, match="before it is defined"):
        generate.build(schema)


def test_unsupported_keyword_is_rejected() -> None:
    with pytest.raises(generate.SchemaError, match="unsupported keywords"):
        generate.build(_schema({"A": {"type": "string", "format": "date-time"}}))


def test_required_untyped_field_is_rejected() -> None:
    with pytest.raises(generate.SchemaError, match="must be optional"):
        generate.build(_schema({"A": _obj({"x": {}}, ["x"])}))


def test_open_named_object_is_rejected() -> None:
    node = {"type": "object", "properties": {"x": {"type": "string"}}}
    with pytest.raises(generate.SchemaError, match="additionalProperties"):
        generate.build(_schema({"A": node}))


def test_optional_and_nullable_are_distinct() -> None:
    py, ts = generate.build(
        _schema({"A": _obj({"opt": {"type": "string"}, "nul": {"type": ["string", "null"]}}, ["nul"])})
    )
    assert "opt: str = None" in py and "nul: Optional[str]" in py
    assert "opt: z.string().optional()" in ts and "nul: z.string().nullable()," in ts


@pytest.mark.parametrize("pattern", ["^\\d+$", "^a.b$", "^[^a]$", "abc$", "^a$b$", "^(?=a)a$", "^ä$"])
def test_non_portable_pattern_is_rejected(pattern: str) -> None:
    with pytest.raises(generate.SchemaError):
        generate.build(_schema({"A": {"type": "string", "pattern": pattern}}))


def test_zod_lengths_count_code_points() -> None:
    _, ts = generate.build(_schema({"A": {"type": "string", "minLength": 1, "maxLength": 5}}))
    assert "codePoints(s)" in ts and "n >= 1 && n <= 5" in ts
    assert ".max(5)" not in ts


def test_integers_are_clamped_to_the_js_safe_range() -> None:
    py, ts = generate.build(_schema({"A": {"type": "integer"}}))
    assert "9007199254740991" in py and "9007199254740991" in ts


def test_unsafe_integer_bound_is_rejected() -> None:
    with pytest.raises(generate.SchemaError, match="safe range"):
        generate.build(_schema({"A": {"type": "integer", "maximum": 2**60}}))
