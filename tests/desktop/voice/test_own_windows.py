"""Noah 2026-11-21: „Wieso kann er seine eigenen Fenster nicht lesen?“ — Ace explains an order's steps (the
brain reads them, then talks, with no further tool) and says what his dev orders mean (spoken by Ace)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ace_desktop import assistant
from ace_desktop.dev_agent import dev_brief
from ace_desktop.projects import pick_project, steps_text
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice import brain_tools
from pipecat.frames.frames import LLMTextFrame, TTSSpeakFrame

PLAN = {
    "title": "Shop-SEO",
    "summary": "Bessere Google-Treffer",
    "steps": [
        {"title": "Produkte prüfen", "kind": "ace", "task": "Alle Produkttexte lesen."},
        {"title": "Shopify öffnen", "kind": "noah", "task": "Öffne Shopify → Einstellungen → Domains."},
    ],
    "noah_needs": ["Shopify-Login"],
}
ROW = {"id": "a" * 12, "title": "Shop-SEO", "state": "waiting", "plan": json.dumps(PLAN),
       "progress": json.dumps([{"state": "erledigt"}])}  # fmt: skip


def test_steps_text_says_who_what_and_state() -> None:
    text = steps_text(ROW)
    assert "Schritt 1 (Ace, erledigt): Produkte prüfen" in text
    assert "Schritt 2 (Noah, offen): Shopify öffnen — Öffne Shopify → Einstellungen → Domains." in text
    assert "Braucht von Noah: Shopify-Login" in text


def test_pick_project_by_title_words_else_the_waiting_one() -> None:
    done = {**ROW, "id": "b" * 12, "title": "Roblox-Recherche", "state": "done"}
    assert pick_project([done, ROW], "roblox")["title"] == "Roblox-Recherche"
    assert pick_project([done, ROW])["title"] == "Shop-SEO"
    assert pick_project([]) is None


def test_dev_brief_says_what_the_states_mean() -> None:
    rows = [{"goal": "Selbstreparatur: Das Gehirn hat mehrfach Dinge behauptet. Prüfe die Werkzeuge.",
             "state": "blocked", "created_at": "2026-11-21T21:25:19Z",
             "note": "Geschützter Bereich: apps/desktop/src/ace_desktop/voice/brain_tools.py — nur Noah."},
            {"goal": "Neuer Knopf", "state": "failed", "created_at": "2026-11-20T10:00:00Z",
             "note": "Claude hat nichts geändert."}]  # fmt: skip
    said = dev_brief(rows)
    assert said.startswith("Die Selbstreparatur vom 21.11. ist nicht übernehmbar, also: die Änderung darf")
    assert "Es ging um: Das Gehirn hat mehrfach Dinge behauptet." in said and "Prüfe" not in said
    assert "Grund: Geschützter Bereich: brain_tools.py — nur Noah." in said  # no path read aloud
    assert "Der Dev-Auftrag vom 20.11. ist fehlgeschlagen" in said
    assert dev_brief([]) == "Es gibt noch keine Dev-Aufträge."


def _brain(tmp_path: Path, llm: Any) -> tuple[Any, list[str]]:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path, evidence_key=lambda: bytes(32))  # test key

    @kernel.registry.tool(domain="projects", operation="read", mutating=False, data_class_out="personal",
                          name="projects.steps")  # fmt: skip
    def steps(auftrag: str = "") -> str:
        """Schritte eines Auftrags."""
        return steps_text(ROW)

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=kernel, llm_stream=llm, on_sleep=on_sleep,
        tools=lambda text: brain_tools.select(text, kernel.registry),
    )  # fmt: skip
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, (TTSSpeakFrame, LLMTextFrame)):
            said.append(frame.text)

    brain.push_frame = capture  # type: ignore[method-assign]
    return brain, said


def _run(brain: Any, sentence: str) -> None:
    async def scenario() -> None:
        await brain._on_transcript(sentence)
        if brain._task is not None:
            await brain._task
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())


def test_the_brain_reads_the_steps_and_explains_one_with_no_further_tool(tmp_path: Path) -> None:
    rounds: list[tuple[list[dict[str, Any]], Any]] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **kw: Any) -> AsyncIterator[Any]:
        rounds.append((list(messages), kw.get("tools")))
        if len(rounds) == 1:
            yield brain_tools.ToolCalls((brain_tools.ToolCall("c0", "projects_steps", "{}"),))
            return
        yield "Klar. Öffne Shopify, dann Einstellungen und Domains. Sag Bescheid, wenn du da bist."

    brain, said = _brain(tmp_path, llm)
    _run(brain, "Kannst du mir Schritt 2 erklären?")
    assert len(rounds) == 2
    assert rounds[1][1] is None  # after reading: no tools in the explaining round
    assert "Öffne Shopify → Einstellungen → Domains." in rounds[1][0][-1]["content"]  # the text went back
    assert "Öffne Shopify, dann Einstellungen" in "".join(said)  # … and the model's words are spoken
    assert "Sag Bescheid, wenn du da bist." in "".join(said)  # the last sentence too (buffer flushed)
    assert "Shopify öffnen — Öffne" not in json.dumps(brain._history)  # the raw plan is never kept
    # Codex r2: nor the words derived from it — only which step was explained (digits carry no order)
    assert brain._history[-1]["content"] == brain_mod._read_placeholder("Schritt 2")
    assert "Einstellungen" not in brain._history[-1]["content"]


def test_a_read_next_to_business_data_hands_nothing_back(tmp_path: Path) -> None:
    rounds: list[Any] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **kw: Any) -> AsyncIterator[Any]:
        rounds.append(messages)
        yield brain_tools.ToolCalls((
            brain_tools.ToolCall("c0", "projects_steps", "{}"),
            brain_tools.ToolCall("c1", "secret_sales", "{}"),
        ))  # fmt: skip

    brain, said = _brain(tmp_path, llm)

    @brain._kernel.registry.tool(domain="crm", operation="read", mutating=False, data_class_out="sensitive",
                                 name="secret.sales")  # fmt: skip
    def sales() -> str:
        """Umsatz."""
        return "Umsatz 999 Euro"

    brain._tools = lambda text: [*brain_tools.select(text, brain._kernel.registry),
                                 brain._kernel.registry.get("secret.sales")]  # fmt: skip
    _run(brain, "Erklär mir Schritt 2 und den Umsatz")
    assert len(rounds) == 1  # no second round: the sensitive result never went to the model
    assert "999" not in json.dumps(rounds) and "999" not in json.dumps(brain._history)


def test_after_a_read_no_tool_runs_even_next_to_another_call(tmp_path: Path) -> None:
    """Codex r1: plan text in the context — a tool wanted afterwards is dropped, also when the read came in
    the same batch as another call."""
    ran: list[str] = []
    rounds: list[Any] = []

    async def llm(messages: list[dict[str, Any]], private: bool = False, **kw: Any) -> AsyncIterator[Any]:
        rounds.append(kw.get("tools"))
        if len(rounds) == 1:
            yield brain_tools.ToolCalls((
                brain_tools.ToolCall("c0", "projects_steps", "{}"),
                brain_tools.ToolCall("c1", "time_now", "{}"),
            ))  # fmt: skip
            return
        yield "Schritt 2 heißt: Shopify öffnen."
        yield brain_tools.ToolCalls((brain_tools.ToolCall("c2", "time_now", "{}"),))  # injected wish

    brain, said = _brain(tmp_path, llm)
    run_calls = brain._run_calls

    async def counted(wanted: Any, *a: Any, **k: Any) -> Any:
        ran.extend(c.name for c in wanted.calls)
        return await run_calls(wanted, *a, **k)

    brain._run_calls = counted  # type: ignore[method-assign]
    _run(brain, "Wie spät ist es und erklär mir Schritt 2")
    assert len(rounds) == 2 and rounds[1] is None  # the read banned tools, though time.now came with it
    assert ran == ["projects_steps", "time_now"]  # the wish after the read (c2) never ran
    assert "Schritt 2 heißt: Shopify öffnen." in "".join(said)


def test_the_read_tool_is_offered_for_step_questions() -> None:
    kernel = assistant.build_desktop_kernel(data_dir=None, evidence_key=lambda: bytes(32))
    names = {s.name for s in brain_tools.select("Erklär mir Schritt 2", kernel.registry)}
    wide = {s.name for s in brain_tools.select("egal", kernel.registry, wide=True)}
    assert "projects.steps" in brain_tools.READS
    if kernel.registry.get("projects.steps") is not None:  # registered with the project desk
        assert "projects.steps" in names and "projects.steps" in wide
