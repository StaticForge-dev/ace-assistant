"""Barge-in diagnosis."""

from __future__ import annotations

import asyncio
from typing import Any

import numpy as np
from ace_desktop.voice.micprobe import MicProbe
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.tests.utils import run_test


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _audio(peak: int) -> InputAudioRawFrame:
    pcm = np.full(320, peak, np.int16)
    return InputAudioRawFrame(audio=pcm.tobytes(), sample_rate=16_000, num_channels=1)


def _probe(lines: list[str], clock: Clock) -> MicProbe:
    return MicProbe(clock=clock, report=lines.append)


def _run(probe: MicProbe, frames: list[Any]) -> None:
    asyncio.run(run_test(probe, frames_to_send=frames, ignore_start=False))


def test_nothing_is_reported_while_ace_is_silent() -> None:
    lines: list[str] = []
    _run(_probe(lines, Clock()), [_audio(9000), _audio(9000)])
    assert lines == []


def test_loud_microphone_and_a_vad_hit_are_reported_as_working() -> None:
    lines, clock = [], Clock()
    probe = _probe(lines, clock)
    _run(
        probe,
        [
            BotStartedSpeakingFrame(),
            _audio(9000),
            VADUserStartedSpeakingFrame(),
            BotStoppedSpeakingFrame(),
        ],
    )
    assert len(lines) == 1
    assert "Spitze 9000" in lines[0] and "VAD-Start 1×" in lines[0]
    assert "Headset" not in lines[0]


def test_a_quiet_microphone_without_vad_names_the_echo_canceller() -> None:
    lines, clock = [], Clock()
    _run(_probe(lines, clock), [BotStartedSpeakingFrame(), _audio(40), BotStoppedSpeakingFrame()])
    assert "zu leise" in lines[0] and "Headset" in lines[0]


def test_no_microphone_audio_at_all_is_named_too() -> None:
    lines, clock = [], Clock()
    _run(_probe(lines, clock), [BotStartedSpeakingFrame(), BotStoppedSpeakingFrame()])
    assert "NICHTS" in lines[0]


def test_a_long_answer_is_reported_once_per_second() -> None:
    """A second of Ace speaking per frame: every second brings one line, plus one when he stops."""
    lines: list[str] = []
    ticking = iter(range(100))
    probe = MicProbe(clock=lambda: float(next(ticking)), report=lines.append)
    _run(
        probe,
        [BotStartedSpeakingFrame(), _audio(9000), _audio(9000), _audio(9000), BotStoppedSpeakingFrame()],
    )
    assert len(lines) == 4
