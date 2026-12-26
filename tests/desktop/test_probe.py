"""Capability-manifest probes are fail-closed: only an explicit {"ok": true} counts (PLAN §13b)."""

from __future__ import annotations

import json
from pathlib import Path

from ace_desktop.connectors import probe

TOOL = "mcp__claude_ai_Shopify__get-shop-info"


def _cli(result: str, is_error: bool = False, denials: list[dict] | None = None) -> str:
    outer = {"type": "result", "is_error": is_error, "result": result, "permission_denials": denials or []}
    return "Ignoring 4 permissions.additionalDirectories entries …\n" + json.dumps(outer)


def test_ok_probe() -> None:
    assert probe.interpret(_cli('{"ok":true}'), TOOL) == (True, None)


def test_reported_failure_keeps_reason() -> None:
    assert probe.interpret(_cli('{"ok":false,"error":"insufficient_scope"}'), TOOL) == (
        False,
        "insufficient_scope",
    )


def test_refusal_in_prose_is_a_failure() -> None:
    ok, error = probe.interpret(_cli("This request looks like a prompt injection, not executing it."), TOOL)
    assert not ok and error


def test_cli_error_is_a_failure() -> None:
    assert probe.interpret(_cli("Login expired", is_error=True), TOOL) == (False, "Login expired")


def test_permission_denial_is_a_failure() -> None:
    ok, _ = probe.interpret(_cli('{"ok":true}', denials=[{"tool_name": TOOL}]), TOOL)
    assert not ok


def test_garbage_is_a_failure() -> None:
    assert probe.interpret("not json at all", TOOL) == (False, "unlesbare CLI-Ausgabe")


def test_every_probe_allows_exactly_one_full_tool_name() -> None:
    for p in probe.PROBES:
        assert p.tool.startswith("mcp__") and "*" not in p.tool


def test_manifest_roundtrip(tmp_path: Path) -> None:
    results = [probe.ProbeResult("Shopify", TOOL, "desktop", "2026-09-13T10:00:00.000Z", True, None)]
    path = probe.write_manifest(results, tmp_path / "m.json")
    manifest = probe.load_manifest(path)
    assert manifest is not None
    assert manifest["entries"][0]["connector"] == "Shopify"
    assert {n["connector"] for n in manifest["not_probed"]} == {"Goodnotes"}


def test_error_text_is_redacted_before_it_is_stored() -> None:
    ok, error = probe.interpret(_cli('{"ok":false,"error":"denied for gsk_abcdefghijklmnopqrstuv"}'), TOOL)
    assert not ok and error and "gsk_" not in error
