"""Noah 2026-11-21: „Ace soll alle Fenster nicht nur öffnen, sondern wirklich lesen, was drinsteht.“"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import assistant
from ace_desktop.tools import ace_windows
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import brain_tools
from pipecat.frames.frames import LLMTextFrame, TTSSpeakFrame

DEV = {
    "id": "app-dev", "type": "list", "title": "Dev-Aufträge", "workspace": "dev",
    "data": {"items": [{"id": "r1", "title": "Selbstreparatur", "detail": "nicht übernehmbar: brain_tools.py",
                        "chip": {"label": "nicht übernehmbar", "tone": "error"}}]},
    "actions": [{"id": "discard:r1", "label_de": "Verwerfen"}],
}  # fmt: skip


class Apps:
    names = ["dev", "trading", "memoryedit"]  # like HudApps.names (a property, never a call)

    def build(self, app: str) -> dict[str, Any]:
        assert app == "dev"
        return DEV


def test_window_text_has_what_noah_sees_never_ids_or_buttons() -> None:
    text = ace_windows.window_text(DEV)
    assert text.splitlines() == ["Dev-Aufträge", "Selbstreparatur", "nicht übernehmbar: brain_tools.py",
                                 "nicht übernehmbar"]  # fmt: skip
    assert "discard" not in text and "error" not in text


def test_names_map_to_windows_and_forms_are_never_read() -> None:
    known = set(Apps().names)
    assert ace_windows.app_for("Dev-Aufträge", known) == "dev"
    assert ace_windows.app_for("das Trading-Fenster", known) is None  # „das“ is no window name
    assert ace_windows.app_for("Trading Fenster", known) == "trading"
    assert ace_windows.app_for("memoryedit", known) is None  # edit forms: never


def _kernel(tmp_path: Path) -> Any:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))  # test key
    ace_windows.register(kernel.registry, Apps())
    return kernel


def test_the_real_hud_apps_window_is_read(tmp_path: Path) -> None:
    """22.11. live check: every windows.read failed with „'list' object is not callable“ — the fake had a
    names() method, the real HudApps a property. This reads through the REAL HudApps."""
    from ace_desktop.hud.apps import HudApps
    from ace_desktop.hud.hub import HudHub

    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))
    ace_windows.register(kernel.registry, HudApps(kernel, HudHub(), checks=lambda: []))
    text = kernel.registry.get("windows.read").fn(fenster="Gedächtnis")
    assert text.startswith("Fenster „memory“")


def test_the_tool_is_sensitive_tainted_and_claude_only(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path)
    spec = kernel.registry.get("windows.read")
    assert spec.data_class_out == "sensitive" and spec.taint_source == "tool"
    assert "windows.read" in {s.name for s in brain_tools.select("egal", kernel.registry, wide=True)}
    free = {s.name for s in brain_tools.select("Lies mir das Dev-Fenster vor", kernel.registry)}
    assert "windows.read" not in free  # never offered to a free brain
    with pytest.raises(LookupError, match="habe ich nicht"):
        spec.fn(fenster="Geheim")


def test_the_brain_reads_a_business_window_through_claude_only(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path)
    rounds: list[dict[str, Any]] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **kw: Any) -> AsyncIterator[Any]:
        rounds.append({"messages": list(messages), **kw})
        if len(rounds) == 1:
            yield brain_tools.ToolCalls(
                (brain_tools.ToolCall("c0", "windows_read", json.dumps({"fenster": "Dev"})),)
            )
            return
        yield "Das heißt: Die Reparatur betrifft eine geschützte Datei, die darf ich nicht selbst ändern."

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel, llm_stream=llm, on_sleep=on_sleep,
        tools=lambda text: brain_tools.select(text, kernel.registry, wide=True),
    )  # fmt: skip
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame | LLMTextFrame):
            said.append(frame.text)

    brain.push_frame = capture  # type: ignore[method-assign]

    async def scenario() -> None:
        await brain._on_transcript("Was bedeutet nicht übernehmbar im Dev-Fenster?")
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert len(rounds) == 2
    assert rounds[1].get("data_class") == "sensitive"  # → the router offers Claude only, never a free brain
    assert rounds[1].get("tools") is None
    assert "nicht übernehmbar: brain_tools.py" in rounds[1]["messages"][-1]["content"]
    assert "geschützte Datei" in "".join(said)
    assert "brain_tools" not in json.dumps(brain._history)  # nothing of the window stays in the history


def test_live_24_11_a_window_read_is_never_dumped_aloud() -> None:
    """„Gibt es was Neues?“ → the brain read the news window AND the trading status in one round: that batch
    is spoken by Ace himself — the raw window text came out, every news title twice."""
    from types import SimpleNamespace

    class Registry:
        def get(self, name: str) -> Any:
            return SimpleNamespace(mutating=False) if name in ("windows.read", "trading.status") else None

    news = "Fenster „news“:\nNachrichten\n1. Nvidia setzt Huang wieder ein\nNvidia setzt Huang wieder ein"
    done = [
        (
            [("windows.read", {"fenster": "news"}), ("trading.status", {})],
            [SimpleNamespace(ok=True, result=news), SimpleNamespace(ok=True, result="Kein Trade offen.")],
        )
    ]
    said = brain_mod._tool_summary(done, Registry())
    assert said.startswith("Kein Trade offen.") and "Nvidia" not in said and "Fenster „news“" in said
    assert brain_mod._read_target("kaputt") == "„…“"


def test_a_window_says_a_repeated_line_once() -> None:
    from ace_desktop.tools.ace_windows import window_text

    window = {"title": "Nachrichten", "data": {"items": [{"title": "A", "detail": "A"}, {"title": "B"}]}}
    assert window_text(window) == "Nachrichten\nA\nB"
