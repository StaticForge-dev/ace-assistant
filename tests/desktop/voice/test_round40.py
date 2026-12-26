"""Codex round 40 — the voice brain (PLAN §7): each fix pinned by a test (docs/plan-audit-gaps-40.md)."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import claude_brain
from test_voice_units import FakeOutcome, _brain, _capturing, _llm_saying, _said


def _line(name: str, **arguments: Any) -> str:
    return "AKTION " + json.dumps({"name": name, "arguments": arguments})


def test_40_08_every_action_line_runs_or_none() -> None:
    offered = {"apps_close", "system_lock"}
    calls = brain_mod._claude_actions(
        _line("apps_close", app="Spotify") + "\n" + _line("system_lock"), offered
    )
    assert calls is not None and [c.name for c in calls] == ["apps_close", "system_lock"]
    assert brain_mod._claude_actions(_line("apps_close") + "\n" + _line("files_delete"), offered) is None


def test_40_03_a_password_sentence_never_reaches_the_brain(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("ok", seen))
    pushed = _capturing(brain)
    asyncio.run(brain._answer("Mein Passwort ist Hunter2-Geheim!"))
    assert seen == [] and brain._history == []
    assert "Passwort" in _said(pushed)[0]


def test_40_07_history_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Gut.", []))
    _capturing(brain)

    async def talk() -> None:
        for n in range(brain_mod.HISTORY_KEEP):
            await brain._answer(f"Satz {n}")

    asyncio.run(talk())
    assert len(brain._history) <= brain_mod.HISTORY_KEEP + 2


def test_40_05_a_reflex_queued_before_a_stop_never_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, calls, _ = _brain(monkeypatch, handled=[FakeOutcome()])
    _capturing(brain)
    old = brain._generation
    brain._generation += 1
    brain._stopped = brain._generation  # „Stopp“ came after the job was queued
    asyncio.run(brain._run_reflex("Öffne YouTube", old))
    assert calls == []


def test_40_01_a_read_text_is_forgotten_after_its_answer() -> None:
    closed: list[bool] = []

    class Cli:
        async def close(self) -> None:
            closed.append(True)

    llm = brain_mod.VoiceLLM.__new__(brain_mod.VoiceLLM)
    llm._claude = Cli()

    async def source() -> AsyncIterator[str]:
        yield "Die Seite sagt …"

    async def run() -> list[str]:
        return [p async for p in llm._then_forget(source())]

    assert asyncio.run(run()) == ["Die Seite sagt …"] and closed == [True]


def test_40_06_a_chatty_cli_without_a_result_hits_the_request_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "chatty.py"
    script.write_text(
        "import sys, time\nsys.stdin.readline()\nwhile True:\n"
        '    print(\'{"type": "system"}\', flush=True)\n    time.sleep(0.05)\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(claude_brain, "REQUEST_TIMEOUT_S", 0.5)
    session = claude_brain.ClaudeSession("x", argv=[sys.executable, str(script)])

    async def ask() -> None:
        try:
            async for _ in session.ask("Hallo"):
                pass
        finally:
            await session.close()

    with pytest.raises(RuntimeError, match="rechtzeitig"):
        asyncio.run(asyncio.wait_for(ask(), 10))
