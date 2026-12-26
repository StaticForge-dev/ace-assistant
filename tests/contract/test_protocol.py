"""Protocol contract: golden fixtures, differential Python ↔ zod acceptance, canonical JSON (PLAN §6)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from ace_protocol import (
    ENVELOPE_KINDS,
    PROTOCOL_VERSION,
    canonical_json,
    dump,
    event_hash,
    parse_envelope,
    sha256_hex,
    utc_now,
)

ROOT = Path(__file__).resolve().parents[2]
PROTOCOL = ROOT / "packages" / "protocol"
FIXTURES = PROTOCOL / "fixtures"
TIMESTAMP = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z$")


def _load(sub: str) -> list[tuple[str, str]]:
    return [(p.name, p.read_text("utf-8")) for p in sorted((FIXTURES / sub).glob("*.json"))]


VALID = _load("valid")
INVALID = _load("invalid")


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / "valid" / name).read_text("utf-8"))


def _mutate(name: str, path: tuple[str, ...], value: object) -> str:
    data = _fixture(name)
    target = data
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return json.dumps(data, ensure_ascii=False)


# (case, raw JSON text, expected acceptance) — both runtimes must agree with the expectation.
DIFFERENTIAL: list[tuple[str, str, bool]] = [
    ("message 500 ascii", _mutate("error.json", ("payload", "message_de"), "a" * 500), True),
    ("message 501 ascii", _mutate("error.json", ("payload", "message_de"), "a" * 501), False),
    ("message 500 astral", _mutate("error.json", ("payload", "message_de"), "😀" * 500), True),
    ("message 501 astral", _mutate("error.json", ("payload", "message_de"), "😀" * 501), False),
    ("message empty", _mutate("error.json", ("payload", "message_de"), ""), False),
    ("id 128", _mutate("error.json", ("id",), "a" * 128), True),
    ("id 129", _mutate("error.json", ("id",), "a" * 129), False),
    ("id leading dash", _mutate("error.json", ("id",), "-abc"), False),
    ("id trailing newline", _mutate("error.json", ("id",), "abc\n"), False),
    ("id non-ascii", _mutate("error.json", ("id",), "é"), False),
    ("ts without millis", _mutate("error.json", ("ts",), "2026-09-13T12:30:00Z"), True),
    ("ts trailing newline", _mutate("error.json", ("ts",), "2026-09-13T12:30:00.000Z\n"), False),
    ("ts microseconds", _mutate("error.json", ("ts",), "2026-09-13T12:30:00.000000Z"), False),
    ("ts lowercase z", _mutate("error.json", ("ts",), "2026-09-13T12:30:00.000z"), False),
    ("ts fullwidth digit", _mutate("error.json", ("ts",), "２026-09-13T12:30:00.000Z"), False),
    ("seq 1.0", _mutate("error.json", ("seq",), 1.0), True),
    ("seq exponent", _mutate("error.json", ("seq",), 11).replace('"seq": 11', '"seq": 1.1e1'), True),
    ("seq 1.5", _mutate("error.json", ("seq",), 1.5), False),
    ("seq max safe", _mutate("error.json", ("seq",), 2**53 - 1), True),
    ("seq beyond safe", _mutate("error.json", ("seq",), 2**53), False),
    ("tool trailing newline", _mutate("command.json", ("payload", "tool"), "app.open\n"), False),
    ("tool with digits", _mutate("command.json", ("payload", "tool"), "app.open2"), True),
    ("url ascii", _mutate("window.json", ("payload", "source", "url"), "https://example.com/a?b=1"), True),
    ("url umlaut", _mutate("window.json", ("payload", "source", "url"), "https://ümlaut.de"), False),
    ("url space", _mutate("window.json", ("payload", "source", "url"), "https://exa mple.com"), False),
]

CANONICAL_VECTORS = [
    '{"b":[1.5,-0.0,1e-7,0.1,100.0,1e15,2.5e-5],"a":"x","\\ud83d\\ude00":1,"ｚ":2,"A":null}',
    '"ctl \\u0001\\n\\t\\"\\\\   </script> ä"',
    "[0.000001, 0.0000001, 5e-324, 1.7e-300, -12.5, 3.14159]",
    '{"nested":{"z":[true,false,null],"y":{}}}',
]


def _accepts(text: str) -> bool:
    try:
        parse_envelope(text)
    except ValueError:
        return False
    return True


@pytest.mark.parametrize(("name", "raw"), VALID, ids=[n for n, _ in VALID])
def test_valid_fixture_roundtrips_unchanged(name: str, raw: str) -> None:
    assert dump(parse_envelope(raw)) == json.loads(raw)


@pytest.mark.parametrize(("name", "raw"), INVALID, ids=[n for n, _ in INVALID])
def test_invalid_fixture_is_rejected(name: str, raw: str) -> None:
    assert not _accepts(raw)


@pytest.mark.parametrize(("case", "text", "expected"), DIFFERENTIAL, ids=[c for c, _, _ in DIFFERENTIAL])
def test_differential_case_python(case: str, text: str, expected: bool) -> None:
    assert _accepts(text) is expected


def test_fixtures_cover_every_kind() -> None:
    assert {json.loads(raw)["kind"] for _, raw in VALID} == set(ENVELOPE_KINDS)


def test_event_fixture_carries_its_real_hash() -> None:
    payload = _fixture("event.json")["payload"]
    assert payload["hash"] == event_hash(payload)


def test_version_matches_schema() -> None:
    schema = json.loads((PROTOCOL / "schema" / "protocol.schema.json").read_text("utf-8"))
    assert PROTOCOL_VERSION == schema["x-protocol-version"]


def test_generated_code_is_current() -> None:
    done = subprocess.run(
        [sys.executable, str(PROTOCOL / "gen" / "generate.py"), "--check"], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr


def test_utc_now_has_wire_format() -> None:
    assert TIMESTAMP.match(utc_now())


def test_python_and_typescript_agree() -> None:
    node = shutil.which("node")
    assert node, "Node is required for the cross-language contract test"
    canonical_inputs = [raw for _, raw in VALID] + CANONICAL_VECTORS
    payload = json.dumps(
        {
            "valid": [raw for _, raw in VALID],
            "invalid": [raw for _, raw in INVALID],
            "differential": [text for _, text, _ in DIFFERENTIAL],
            "canonical": canonical_inputs,
        }
    )
    done = subprocess.run(
        [node, "--no-warnings", str(PROTOCOL / "ts" / "scripts" / "roundtrip.ts")],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=PROTOCOL / "ts",
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)

    # identical parsed documents
    assert result["parsed"] == [dump(parse_envelope(raw)) for _, raw in VALID]
    # zod rejects every invalid fixture too
    assert result["rejected"] == [True] * len(INVALID)
    # both runtimes accept exactly the same differential cases
    assert result["accepted"] == [expected for _, _, expected in DIFFERENTIAL]
    # canonical JSON and hashes are bit-identical
    python_canonical = [canonical_json(json.loads(text)) for text in canonical_inputs]
    assert result["canonical"] == python_canonical
    assert result["hashes"] == [sha256_hex(text) for text in python_canonical]
    assert result["eventHashes"] == [_fixture("event.json")["payload"]["hash"]]
    # a TS-built envelope (JS timestamp) is accepted by pydantic unchanged
    generated = parse_envelope(json.dumps(result["generated"]))
    assert dump(generated) == result["generated"]
    assert TIMESTAMP.match(result["generated"]["ts"])


# --- 6.01: per type, PLAN §6's required fields and allowed states (lists from the PLAN, not the schema) ---

REQUIRED = {
    "command.json": ("id", "tool", "args", "target", "job_id", "idempotency_key", "provenance"),
    "command_result.json": ("command_id", "status"),
    "job.json": (
        "id", "agent", "goal", "target", "status", "lease", "attempts", "budget", "created_by",
        "correlation_id", "idempotency_key", "tainted", "error",
    ),
    "tool.json": (
        "name", "version", "domain", "description", "params", "risk", "readonly", "data_class_out", "target",
        "idempotent", "mutating",
    ),
    "artifact.json": (
        "artifact_id", "sha256", "mime", "size", "source", "created_at", "retention_until", "upload_state",
    ),
}  # fmt: skip
STATES = {
    ("command_result.json", "status"): ("ok", "error", "needs_approval", "needs_reconciliation"),
    ("job.json", "status"): (
        "queued", "leased", "running", "succeeded", "failed", "timed_out", "cancelled",
        "needs_reconciliation",
    ),
    ("artifact.json", "upload_state"): ("pending", "partial", "verified", "failed"),
    ("tool.json", "risk"): ("auto", "ask", "blocked"),
    ("tool.json", "data_class_out"): ("public", "personal", "sensitive"),
    ("command.json", "target"): ("core", "desktop"),
}  # fmt: skip


@pytest.mark.parametrize(
    ("name", "field"), [(n, f) for n, fields in REQUIRED.items() for f in fields], ids=lambda v: str(v)
)
def test_each_required_field_of_a_type_is_enforced(name: str, field: str) -> None:
    data = _fixture(name)
    del data["payload"][field]
    assert not _accepts(json.dumps(data, ensure_ascii=False))


@pytest.mark.parametrize(("where", "allowed"), list(STATES.items()), ids=lambda v: str(v))
def test_exactly_the_plan_states_are_allowed(where: tuple[str, str], allowed: tuple[str, ...]) -> None:
    name, field = where
    for value in allowed:
        assert _accepts(_mutate(name, ("payload", field), value)), value
    for value in ("bogus", "", "OK", None):
        assert not _accepts(_mutate(name, ("payload", field), value)), value
