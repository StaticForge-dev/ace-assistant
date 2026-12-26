"""PLAN §10 „clipboard.* notify.*“: the clipboard is foreign content, Noah's keys never go onto it."""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.reflex.correct import normalize
from ace_desktop.reflex.fastpath import _single_action
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import clipboard as clip_tools
from ace_kernel import build_kernel
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Hub:
    connected = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def publish(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="clip",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    board: dict[str, str | None] = {"text": "Hallo\x07 Welt"}
    hub = Hub()
    env = ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch, data_dir=tmp_path, hud=hub)
    clip_tools.register(kernel.registry, env, reader=lambda: board["text"],
                        writer=lambda text: board.__setitem__("text", text))  # fmt: skip
    monkeypatch.setattr("ace_desktop.keys.secret_values", lambda: ["geheim-schluessel-1234"])

    class S:
        pass

    s = S()
    s.kernel, s.board, s.hub = kernel, board, hub  # type: ignore[attr-defined]
    return s


def noah() -> ExecContext:
    ctx = ExecContext(actor="noah", correlation_id=uuid.uuid4().hex, live=True)
    ctx.add_provenance("noah")
    return ctx


def test_reading_taints_the_job_and_masks_keys(setup: Any) -> None:
    setup.board["text"] = "Notiz: geheim-schluessel-1234 und mehr"
    ctx = noah()
    out = setup.kernel.executor.execute("clipboard.read", {}, ctx)
    assert out.ok and "geheim-schluessel-1234" not in str(out.result) and "Notiz:" in str(out.result)
    assert ctx.is_tainted(setup.kernel.policy.config.taint_sources)  # foreign content from now on
    then = setup.kernel.executor.execute("clipboard.write", {"text": "weiter"}, ctx)
    assert then.status == "needs_approval"


def test_show_puts_it_in_a_window_and_never_says_it(setup: Any) -> None:
    out = setup.kernel.executor.execute("clipboard.show", {}, noah())
    assert out.ok and "Hallo" not in str(out.result)
    window = setup.hub.sent[-1]["payload"]
    assert window["id"] == "app-clipboard" and "Hallo Welt" in window["data"]["text"]  # control char gone


def test_an_empty_clipboard_is_said(setup: Any) -> None:
    setup.board["text"] = None
    out = setup.kernel.executor.execute("clipboard.read", {}, noah())
    assert not out.ok and "kein Text" in str(out.error)


def test_writing_never_puts_a_key_on_the_clipboard(setup: Any) -> None:
    ok = setup.kernel.executor.execute("clipboard.write", {"text": "Einkaufsliste: Milch"}, noah())
    assert ok.ok and setup.board["text"] == "Einkaufsliste: Milch"
    bad = setup.kernel.executor.execute("clipboard.write", {"text": "key geheim-schluessel-1234"}, noah())
    assert not bad.ok and setup.board["text"] == "Einkaufsliste: Milch"
    long = setup.kernel.executor.execute("clipboard.write", {"text": "x" * 20_001}, noah())
    assert not long.ok


def test_the_kill_switch_stops_writing(setup: Any) -> None:
    setup.kernel.killswitch.trigger("test")
    try:
        out = setup.kernel.executor.execute("clipboard.write", {"text": "hallo"}, noah())
        assert not out.ok and setup.board["text"] == "Hallo\x07 Welt"
    finally:
        setup.kernel.killswitch.clear("noah")


def test_a_notice_is_a_toast(setup: Any) -> None:
    out = setup.kernel.executor.execute("notify.show", {"text": "Clip ist fertig", "tone": "ok"}, noah())
    assert out.ok and setup.hub.sent[-1] == {
        "kind": "toast",
        "payload": {"tone": "ok", "text": "Clip ist fertig"},
    }


@pytest.mark.parametrize(
    "sentence",
    ["Zeig mir die Zwischenablage", "Was ist in meiner Zwischenablage?", "Öffne die Zwischenablage"],
)
def test_reflex(sentence: str) -> None:
    call = _single_action(normalize(sentence))
    assert call is not None and call.tool == "clipboard.show"


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("ACE_LIVE_DESKTOP") != "1",
    reason="overwrites Noah's real clipboard (only text is put back) — only with ACE_LIVE_DESKTOP=1",
)
def test_the_real_clipboard_round_trip() -> None:
    before = clip_tools.read_text()
    try:
        clip_tools.write_text("Ace-Test 123")
        assert clip_tools.read_text() == "Ace-Test 123"
    finally:
        if before is not None:
            clip_tools.write_text(before)


def test_a_key_across_the_cut_is_still_masked(setup: Any) -> None:
    """Codex round 1: masked as a whole before cutting."""
    setup.board["text"] = "x" * (clip_tools.MAX_READ - 10) + "geheim-schluessel-1234"
    out = setup.kernel.executor.execute("clipboard.read", {}, noah())
    assert out.ok and "geheim-schl" not in str(out.result)


def test_a_notice_never_shows_a_key(setup: Any) -> None:
    out = setup.kernel.executor.execute("notify.show", {"text": "Key: geheim-schluessel-1234"}, noah())
    assert out.ok and "geheim" not in setup.hub.sent[-1]["payload"]["text"]


def test_showing_from_a_tainted_job_needs_approval(setup: Any) -> None:
    """Codex round 1: a window on Noah's screen is an action — not from foreign content without his OK."""
    ctx = noah()
    ctx.add_provenance("web", "https://example.com")
    out = setup.kernel.executor.execute("clipboard.show", {}, ctx)
    assert out.status == "needs_approval" and setup.hub.sent == []


def test_an_overlong_notice_is_refused_not_cut(setup: Any) -> None:
    """Codex round 2: cutting before masking could leave half a key — too long is refused."""
    out = setup.kernel.executor.execute(
        "notify.show", {"text": " " * 19_990 + "geheim-schluessel-1234"}, noah()
    )
    assert not out.ok and setup.hub.sent == []
    edge = " " * 1_150 + "geheim-schluessel-1234"  # fits the limit: masked as a whole, then shortened
    assert setup.kernel.executor.execute("notify.show", {"text": edge}, noah()).ok
    assert "geheim" not in setup.hub.sent[-1]["payload"]["text"]


def test_only_control_characters_are_no_text(setup: Any) -> None:
    out = setup.kernel.executor.execute("clipboard.write", {"text": "\x07\x08"}, noah())
    assert not out.ok and setup.board["text"] == "Hallo\x07 Welt"  # nothing cleared
