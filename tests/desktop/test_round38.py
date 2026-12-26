"""Codex audit round 38 (PLAN §8 agent system): cancel, pause and the window say only what is measured."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import agents as agents_mod
from ace_desktop.agents import CANCELLED_TEXT, AgentBoard, agents_window, load_profiles, parse_profile
from ace_kernel.db import Database
from test_agents import kernel, noah, profiles  # noqa: F401 — the fixture is used by name


@pytest.fixture(autouse=True)
def _fast_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agents_mod, "PAUSED_WAIT_S", 0.0)


def board(tmp_path: Path) -> AgentBoard:
    return AgentBoard(Database(tmp_path / "d.db"))


def test_38_02_a_run_started_after_the_cancel_is_never_hit(tmp_path: Path) -> None:
    b = board(tmp_path)
    with b.activity("operator", "A"):
        assert b.cancel("operator") == ["A"]
        assert agents_mod.should_stop()
    with b.activity("operator", "B"):  # starts after the cancel: its own generation
        assert not agents_mod.should_stop()
        assert b.cancel("operator") == ["B"]


def test_38_03_a_paused_agent_admits_no_round_and_the_pause_sees_a_running_one(tmp_path: Path) -> None:
    b = board(tmp_path)
    seen: list[list[str]] = []

    class Clock:
        async def round(self) -> str:
            b.pause("trader")  # pause while this round runs: it shows as running, the next one skips
            seen.append([t.label for t in b.tracks("trader") if t.running_since is not None])
            return "ok"

    clock = b.watch("trader", "Paper", Clock())
    assert asyncio.run(clock.round()) == "ok" and seen == [["Paper"]]
    assert asyncio.run(clock.round()) is False and len(seen) == 1


def test_38_04_a_cancelled_round_is_never_shown_as_ready(tmp_path: Path) -> None:
    b = board(tmp_path)

    class Hang:
        async def round(self) -> None:
            await asyncio.sleep(10)

    clock = b.watch("trader", "Paper", Hang())

    async def go() -> None:
        task = asyncio.create_task(clock.round())
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    [track] = b.tracks("trader")
    assert track.last_error == CANCELLED_TEXT


def test_38_05_overlapping_rounds_keep_the_track_running_until_the_last_ends(tmp_path: Path) -> None:
    b = board(tmp_path)
    states: list[bool] = []

    class Slow:
        async def round(self, wait: float) -> None:
            await asyncio.sleep(wait)

    clock = b.watch("trader", "Paper", Slow())

    async def go() -> None:
        long = asyncio.create_task(clock.round(0.05))
        short = asyncio.create_task(clock.round(0.01))
        await short
        states.append(b.tracks("trader")[0].running_since is not None)
        await long
        states.append(b.tracks("trader")[0].running_since is not None)

    asyncio.run(go())
    assert states == [True, False]


def test_38_06_a_service_without_a_round_is_no_clock_and_a_dead_clock_is_not_ready(tmp_path: Path) -> None:
    b = board(tmp_path)
    b.watch("trader", "Nichts", object())
    assert b.tracks("trader") == []

    class Clock:
        async def round(self) -> None:
            return None

    b.watch("trader", "Paper", Clock())
    b.service_ended("trader", "Paper", RuntimeError("weg"))
    [track] = b.tracks("trader")
    assert not track.clock and track.ended and track.ended.startswith("Zeitgeber beendet")
    good, _ = load_profiles(Path(__file__).resolve().parents[2] / "config" / "agents")
    window = agents_window(good, [], b)
    [item] = [i for i in window["data"]["items"] if i["id"] == "agent-trader"]
    assert item["chip"]["label"] == "Fehler"


def test_38_07_cancel_says_requested_and_names_what_cannot_be_cancelled(kernel: Any, tmp_path: Path) -> None:  # noqa: F811
    from ace_desktop.tools import agents as agent_tools

    b = board(tmp_path)
    good, broken = profiles()
    agent_tools.register(kernel, None, b, good, broken)
    with b.activity("operator", "Auftrag"):
        out = kernel.executor.execute("agents.cancel", {"agent": "operator"}, noah())
        assert out.ok and "Abbruch angefordert" in str(out.result) and "Abgebrochen" not in str(out.result)


def test_38_08_a_broken_profile_never_shows_the_file_text(tmp_path: Path) -> None:
    (tmp_path / "x.yaml").write_text("name: x\npassword: [hunter2-secret\n", "utf-8")
    _, broken = load_profiles(tmp_path)
    assert broken and "hunter2" not in broken[0].reason and broken[0].reason.startswith("kein gültiges YAML")


def test_38_10_a_blank_capability_is_no_capability() -> None:
    raw = {"name": "xx", "title": "X", "role": "r", "location": "desktop", "model": "keins",
           "status": "gebaut", "budget": "0", "capabilities": ["   "]}  # fmt: skip
    with pytest.raises(ValueError):
        parse_profile(raw, "xx")


def test_38_11_no_button_vanishes_silently(tmp_path: Path) -> None:
    b = board(tmp_path)
    good, _ = load_profiles(Path(__file__).resolve().parents[2] / "config" / "agents")

    class Clock:
        async def round(self) -> None:
            return None

    for p in good:
        b.watch(p.name, "Uhr", Clock())
    window = agents_window(good, [], b)
    assert len(window["actions"]) <= agents_mod.MAX_ACTIONS
    offered = len(window["actions"]) - 1
    wanted = sum(1 for p in good if p.status != "geplant")
    entries = [i for i in window["data"]["items"] if i.get("action")]
    assert offered + len(entries) >= wanted  # every pause/resume reachable by a click
    assert {i["action"] for i in entries} <= {
        f"agents_{k}:{p.name}" for p in good for k in ("pause", "resume")
    }


def test_38_r1_one_dead_service_never_stops_its_twin_and_a_round_never_clears_it(tmp_path: Path) -> None:
    b = board(tmp_path)

    class Clock:
        async def round(self) -> str:
            return "ok"

    one, _two = b.watch("trader", "Paper", Clock()), b.watch("trader", "Paper", Clock())
    b.service_ended("trader", "Paper", RuntimeError("weg"))
    assert b.tracks("trader")[0].clock  # the twin still runs
    b.service_ended("trader", "Paper", None)
    asyncio.run(one.round())  # a late round succeeds: the stop stays shown
    [track] = b.tracks("trader")
    assert not track.clock and track.ended == "Zeitgeber beendet"


def test_38_r1_error_texts_hide_paths(tmp_path: Path) -> None:
    text = agents_mod._error_text(OSError(r"kann C:\Users\noah\geheim\a.txt nicht lesen"))
    assert "noah" not in text and "<Pfad>" in text


def test_38_r2_a_path_with_spaces_is_masked_whole() -> None:
    text = agents_mod._error_text(OSError(r"kann C:\Users\Noah Example\Docs\privat.txt nicht lesen"))
    assert "Example" not in text and "privat" not in text and "<Pfad>" in text


def test_38_r3_a_path_with_an_apostrophe_is_masked_whole() -> None:
    text = agents_mod._error_text(OSError(r"kann C:\Users\Noah O'Connor\Docs\privat.txt nicht lesen"))
    assert "Connor" not in text and "privat" not in text and "<Pfad>" in text
