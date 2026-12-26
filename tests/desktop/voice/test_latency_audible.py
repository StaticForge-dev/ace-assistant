"""Latency „hörbar“ (plan-audit 1.27): Ace-OS reports when the answer became audible; one line per answer."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ace_desktop.latency_view import latency_window
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.latency import LatencyTracker, summary


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _answered(tmp_path: Path) -> tuple[LatencyTracker, Clock, Path, str]:
    from pipecat.frames.frames import TTSAudioRawFrame
    from pipecat.tests.utils import run_test

    clock = Clock()
    brain = SimpleNamespace(
        turn=brain_mod.TurnTimes(vad_stop=clock.now - 1.0, transcript=clock.now - 0.6), backchannel_live=False
    )
    log = tmp_path / "lat.jsonl"
    tracker = LatencyTracker(brain, log, engine=lambda: "x", clock=clock)  # type: ignore[arg-type]
    down, _up = asyncio.run(run_test(tracker, frames_to_send=[TTSAudioRawFrame(bytes(320), 16000, 1)]))
    sent = [f.message for f in down if getattr(f, "message", None)]
    assert sent and sent[0]["type"] == "latency"
    return tracker, clock, log, sent[0]["id"]


def _rows(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text("utf-8").splitlines()]


def test_the_hud_s_report_adds_the_audible_time(tmp_path: Path) -> None:
    tracker, clock, log, mid = _answered(tmp_path)
    clock.now += 0.190  # report back 190 ms after the first frame left: 180 ms in the HUD + 10 ms round trip
    tracker.audible({"type": "audible", "id": mid, "delay_ms": 180})
    tracker.audible({"type": "audible", "id": mid, "delay_ms": 50})  # once per answer
    rows = _rows(log)
    assert len(rows) == 2 and rows[1]["audible_ms"] == rows[0]["total_ms"] + 185 == 1185
    assert rows[1]["rtt_ms"] == 10
    table = {r["stufe"][:6]: r for r in latency_window(log)["data"]["rows"]}
    assert table["Hörbar"]["n"] == "1" and table["Gesamt"]["n"] == "1"
    assert "letzte 1 Antworten" in latency_window(log)["title"]
    assert summary(log).startswith("1 Antworten") and "audible_ms" in summary(log)


@pytest.mark.parametrize(
    "message",
    [
        {"type": "audible", "delay_ms": -5},
        {"type": "audible", "delay_ms": 60_000},
        {"type": "audible", "delay_ms": True},
        {"type": "audible", "delay_ms": "200"},
        {"type": "other", "delay_ms": 200},
        "audible",
        None,
    ],
)
def test_nonsense_from_the_channel_is_ignored(tmp_path: Path, message: Any) -> None:
    tracker, clock, log, mid = _answered(tmp_path)
    clock.now += 0.3
    if isinstance(message, dict):
        message = {"id": mid, **message}
    tracker.audible(message)
    assert len(_rows(log)) == 1


def test_a_late_or_unasked_report_is_not_counted(tmp_path: Path) -> None:
    tracker, clock, log, mid = _answered(tmp_path)
    clock.now += 0.3
    tracker.audible({"type": "audible", "id": "older-answer", "delay_ms": 200})  # Codex r1: wrong answer
    tracker.audible({"type": "audible", "id": mid, "delay_ms": 400})  # longer than the round trip: impossible
    clock.now += 11  # another turn's sound
    tracker.audible({"type": "audible", "id": mid, "delay_ms": 200})
    fresh = LatencyTracker(SimpleNamespace(), tmp_path / "other.jsonl", engine=lambda: "x", clock=clock)  # type: ignore[arg-type]
    fresh.audible({"type": "audible", "delay_ms": 200})  # nothing measured yet
    assert len(_rows(log)) == 1 and not (tmp_path / "other.jsonl").exists()


def test_the_log_splits_brain_from_voice_and_names_who_understood(tmp_path: Path) -> None:
    """18.11.: first audio sometimes 4-7 s after the first piece, and the slow local STT was unseen."""
    from pipecat.frames.frames import TTSAudioRawFrame
    from pipecat.tests.utils import run_test

    clock = Clock()
    turn = brain_mod.TurnTimes(vad_stop=clock.now - 3.0, transcript=clock.now - 2.5, decided=clock.now - 2.0)
    turn.marks["text"] = clock.now - 0.5  # the first sentence reached the voice 1.5 s after the first piece
    brain = SimpleNamespace(turn=turn, backchannel_live=False)
    log = tmp_path / "lat.jsonl"
    tracker = LatencyTracker(brain, log, engine=lambda: "x", clock=clock, stt=lambda: "local")  # type: ignore[arg-type]
    asyncio.run(run_test(tracker, frames_to_send=[TTSAudioRawFrame(bytes(320), 16000, 1)]))
    row = _rows(log)[0]
    assert row["text_ms"] == 1500 and row["tts_first_audio_ms"] == 2000 and row["stt"] == "local"


@pytest.mark.parametrize(("path", "logged"), [("llm", True), ("llm-tools", True), ("reflex", False)])
def test_a_brain_answer_logs_its_memory_lookup_and_cache_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, logged: bool
) -> None:
    """Noah 20.11.: the first answer after a pause is slow — the log says whether the cache missed."""
    from ace_desktop.voice import claude_voice
    from pipecat.frames.frames import TTSAudioRawFrame
    from pipecat.tests.utils import run_test

    stats = {"facts_ms": 40, "cache_read": 0, "cache_write": 9000, "fresh_in": 30}
    monkeypatch.setattr(claude_voice, "TURN_STATS", dict(stats))
    clock = Clock()
    turn = brain_mod.TurnTimes(vad_stop=clock.now - 1.0, transcript=clock.now - 0.6, path=path)
    brain = SimpleNamespace(turn=turn, backchannel_live=False)
    log = tmp_path / "lat.jsonl"
    tracker = LatencyTracker(brain, log, engine=lambda: "x", clock=clock)  # type: ignore[arg-type]
    asyncio.run(run_test(tracker, frames_to_send=[TTSAudioRawFrame(bytes(320), 16000, 1)]))
    row = _rows(log)[0]
    assert all(row.get(k) == v for k, v in stats.items()) is logged
