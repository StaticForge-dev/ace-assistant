"""„Mhm“ in Noah's thinking pauses.

Only inside a long turn that is still open, never while Ace prepares or speaks an answer, never after a
finished question, at most every ``BACKCHANNEL_GAP_S`` — and Ace's own „mhm“ never becomes Noah's sentence."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.noise import is_noise
from pipecat.frames.frames import TTSSpeakFrame


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _brain(enabled: bool = True) -> tuple[Any, list[str], Clock]:
    clock = Clock()

    async def on_sleep(_reason: str) -> None: ...

    brain = brain_mod.AceBrain(
        kernel=object(), llm_stream=None, on_sleep=on_sleep, clock=clock, backchannel=enabled
    )
    said: list[str] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        if isinstance(frame, TTSSpeakFrame):
            said.append(frame.text)

    brain.push_frame = capture
    brain._turn_open, brain._speaking = True, False
    brain._turn_began = (clock.now - 4, False)
    return brain, said, clock


def _pause(brain: Any) -> None:
    asyncio.run(brain._backchannel_after(0))


def test_a_pause_in_a_long_turn_gets_a_short_mhm() -> None:
    brain, said, _ = _brain()
    _pause(brain)
    assert said == ["Mhm."]


def test_never_more_often_than_the_gap() -> None:
    brain, said, clock = _brain()
    _pause(brain)
    clock.now += 2
    _pause(brain)
    assert said == ["Mhm."]
    clock.now += brain_mod.BACKCHANNEL_GAP_S
    _pause(brain)
    assert said == ["Mhm.", "Mhm."]


@pytest.mark.parametrize(
    "situation",
    ["short_turn", "turn_over", "noah_speaks", "ace_speaks", "question", "asleep", "answer_prepared"],
)
def test_no_mhm_when_it_would_be_wrong(situation: str) -> None:
    brain, said, clock = _brain()
    if situation == "short_turn":
        brain._turn_began = (clock.now - 1, False)
    elif situation == "turn_over":
        brain._turn_open = False
    elif situation == "noah_speaks":
        brain._speaking = True
    elif situation == "ace_speaks":
        brain._bot_speaking = True
    elif situation == "question":
        brain._pieces = ["Wie spät ist es?"]
    elif situation == "asleep":
        brain._is_awake = lambda: False
    elif situation == "answer_prepared":
        brain._answering = ("Wie geht's", 0)
    _pause(brain)
    assert said == []


def test_off_unless_the_server_turns_it_on() -> None:
    brain, said, _ = _brain(enabled=False)

    async def scenario() -> None:
        brain._backchannel_soon()
        assert brain._backchannel_wait is None

    asyncio.run(scenario())
    assert said == []


@pytest.mark.parametrize("heard", ["Mhm.", "mhm", "Hm?", "Hmm."])
def test_aces_own_mhm_never_becomes_noahs_sentence(heard: str) -> None:
    assert is_noise(heard)


@pytest.mark.parametrize("answered", [False, True])
def test_a_mhm_is_never_measured_as_an_answer(tmp_path: Any, answered: bool) -> None:
    from ace_desktop.voice.latency import LatencyTracker
    from pipecat.frames.frames import TTSAudioRawFrame
    from pipecat.tests.utils import run_test

    brain, _, clock = _brain()
    brain.turn = brain_mod.TurnTimes(vad_stop=clock.now)
    if answered:  # control: a real answer has its transcript and IS measured
        brain.turn.transcript = clock.now + 0.4
    tracker = LatencyTracker(brain, tmp_path / "lat.jsonl", engine=lambda: "x", clock=clock)
    asyncio.run(run_test(tracker, frames_to_send=[TTSAudioRawFrame(bytes(320), 16000, 1)]))
    assert (tmp_path / "lat.jsonl").exists() is answered


def test_only_mhm_never_a_word_that_could_answer_a_question() -> None:
    """Codex 2026-10-15: an echoed „Ja.“ could be read as Noah's approval."""
    assert all(is_noise(word) for word in brain_mod.BACKCHANNEL_WORDS)


@pytest.mark.parametrize("event", ["noah_goes_on", "answer_starts"])
def test_a_queued_mhm_is_flushed_before_noah_or_the_answer(event: str) -> None:
    """Codex 2026-10-15: cancelling the timer cannot take back speech already handed to the TTS."""
    from pipecat.frames.frames import VADUserStartedSpeakingFrame
    from pipecat.processors.frame_processor import FrameDirection

    brain, said, _ = _brain()
    flushed: list[bool] = []

    async def interrupt() -> None:
        flushed.append(True)

    brain.broadcast_interruption = interrupt
    _pause(brain)
    assert said == ["Mhm."] and brain.backchannel_live

    async def scenario() -> None:
        if event == "noah_goes_on":
            await brain.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        else:
            await brain._on_transcript("Wie spät ist es?")

    import contextlib

    with contextlib.suppress(Exception):  # the reflex/answer part is not what this test checks
        asyncio.run(scenario())
    assert flushed and not brain.backchannel_live


def test_an_english_translation_after_a_german_lead_is_spoken() -> None:
    """Codex 2026-10-15: „Die Übersetzung lautet. You are on your way.“ lost the translation."""
    meta = brain_mod.MetaFilter(english_ok=True)
    out = meta.feed("Die Übersetzung lautet. You are on your way to the top.") + meta.flush()
    assert out == ["Die Übersetzung lautet.", " You are on your way to the top."]


def test_no_measurement_while_a_mhm_plays(tmp_path: Any) -> None:
    from ace_desktop.voice.latency import LatencyTracker
    from pipecat.frames.frames import TTSAudioRawFrame
    from pipecat.tests.utils import run_test

    brain, _, clock = _brain()
    brain.turn = brain_mod.TurnTimes(vad_stop=clock.now, transcript=clock.now + 0.3)
    brain.backchannel_live = True
    tracker = LatencyTracker(brain, tmp_path / "lat.jsonl", engine=lambda: "x", clock=clock)
    asyncio.run(run_test(tracker, frames_to_send=[TTSAudioRawFrame(bytes(320), 16000, 1)]))
    assert not (tmp_path / "lat.jsonl").exists()
