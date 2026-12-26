"""Wake phrase "(Ace,) wach auf" while sleeping."""

from __future__ import annotations

import asyncio
from typing import Any

import numpy as np
import pytest
from ace_desktop.voice.gate import WakeGate
from ace_desktop.voice.wakephrase import (
    FRAME,
    MAX_SECS,
    ROLL_SECS,
    TAIL_SECS,
    PhraseSpotter,
    is_wake_phrase,
)
from pipecat.frames.frames import InputAudioRawFrame, OutputTransportMessageUrgentFrame
from pipecat.tests.utils import SleepFrame, run_test


@pytest.mark.parametrize(
    "text",
    ["Ace, wach auf!", "wach auf", " Wache auf.", "Eis, wach auf", "Ace wachauf", "Hey, wach auf, Ace."],
)
def test_wake_phrases(text: str) -> None:
    assert is_wake_phrase(text)


@pytest.mark.parametrize(
    "text",
    ["Ace", "Eis", "Ich bin heute früh aufgewacht", "Wachsam bleiben", "auf", "Untertitel von ZDF", ""],
)
def test_not_wake_phrases(text: str) -> None:
    assert not is_wake_phrase(text)


# Frames whose first sample is 1 count as speech for the fake VAD, 0 as silence.
def _frames(pattern: str) -> np.ndarray:
    return np.concatenate([np.full(FRAME, int(c), np.int16) for c in pattern])


def _spotter() -> PhraseSpotter:
    return PhraseSpotter(lambda frame: float(frame[0]))


def test_short_utterance_comes_out_once_after_the_pause() -> None:
    spotter = _spotter()
    assert spotter.feed(_frames("0" * 10 + "1" * 30)) == []  # still talking
    done = spotter.feed(_frames("0" * 20))
    assert len(done) == 1
    assert int(done[0].sum()) == 30 * FRAME  # all speech frames, plus some pre-roll/tail silence
    assert spotter.feed(_frames("0" * 20)) == []


def test_blips_are_not_transcribed() -> None:
    spotter = _spotter()
    assert spotter.feed(_frames("1" * 3 + "0" * 20)) == []  # ~100 ms click
    assert len(spotter.feed(_frames("1" * 30 + "0" * 20))) == 1  # the next short one works


def test_long_sound_is_looked_into_at_its_newest_part() -> None:
    """Noah 2026-09-25: "Ace, wach auf" over music was dropped with the music. Now long sound yields its
    newest seconds — while it goes on (every ROLL_SECS) and once when it ends — never the whole minute."""
    spotter = _spotter()
    per_second = 16_000 // FRAME
    endless = spotter.feed(_frames("1" * int((MAX_SECS + 3 * ROLL_SECS) * per_second)))
    assert len(endless) >= 2  # rolling looks while the music plays on
    assert all(len(piece) <= (TAIL_SECS + 0.1) * 16_000 for piece in endless)
    ending = spotter.feed(_frames("0" * 20))
    assert len(ending) == 1 and len(ending[0]) <= (TAIL_SECS + 0.1) * 16_000  # the tail when it stops


class NeverDetector:
    def detected(self, pcm: Any) -> bool:
        return False

    def reset(self) -> None:
        pass


def _audio(pattern: str) -> InputAudioRawFrame:
    return InputAudioRawFrame(audio=_frames(pattern).tobytes(), sample_rate=16_000, num_channels=1)


def _run(gate: WakeGate) -> list[Any]:
    frames = [_audio("1" * 30), _audio("0" * 20), SleepFrame(0.2), _audio("0" * 2)]
    down, _ = asyncio.run(run_test(gate, frames_to_send=frames))
    return down


def test_spoken_wach_auf_wakes_ace() -> None:
    heard: list[int] = []
    gate = WakeGate(NeverDetector(), spotter=_spotter())
    gate.transcribe = lambda pcm: heard.append(len(pcm)) or "Ace, wach auf."
    down = _run(gate)
    states = [f.message for f in down if isinstance(f, OutputTransportMessageUrgentFrame)]
    assert heard and states == [{"type": "state", "state": "awake", "reason": "wakephrase"}]
    assert gate.state == "awake"
    assert len([f for f in down if isinstance(f, InputAudioRawFrame)]) == 1  # only audio after waking passes


def test_other_speech_keeps_ace_asleep_and_nothing_passes() -> None:
    gate = WakeGate(NeverDetector(), spotter=_spotter())
    gate.transcribe = lambda pcm: "Wie wird das Wetter morgen?"
    down = _run(gate)
    assert gate.state == "sleeping"
    assert not [f for f in down if isinstance(f, InputAudioRawFrame | OutputTransportMessageUrgentFrame)]


def test_broken_transcriber_does_not_break_the_gate() -> None:
    def boom(pcm: np.ndarray) -> str:
        raise RuntimeError("kaputt")

    gate = WakeGate(NeverDetector(), spotter=_spotter())
    gate.transcribe = boom
    _run(gate)
    assert gate.state == "sleeping"


def test_without_whisper_only_the_wake_word_works() -> None:
    gate = WakeGate(NeverDetector(), spotter=_spotter())  # transcribe never set
    _run(gate)
    assert gate.state == "sleeping"


def test_a_phrase_heard_before_a_state_change_does_not_wake_later() -> None:
    """Codex M3 follow-up: woken by the button and sent back to sleep while Whisper still ran — the old
    "wach auf" must not wake Ace a second time."""
    gate = WakeGate(NeverDetector(), spotter=_spotter())
    started = asyncio.Event()
    release = asyncio.Event()

    async def scenario() -> None:
        loop = asyncio.get_running_loop()

        def slow(pcm: np.ndarray) -> str:
            loop.call_soon_threadsafe(started.set)
            asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
            return "Ace, wach auf"

        gate.transcribe = slow

        async def meanwhile() -> None:
            await started.wait()
            gate.state = "awake"  # the hotkey woke him …
            gate._generation += 1
            gate.state = "sleeping"  # … and "geh schlafen" sent him back
            gate._generation += 1
            release.set()

        frames = [_audio("1" * 30), _audio("0" * 20), SleepFrame(0.5), _audio("0" * 2)]
        await asyncio.gather(run_test(gate, frames_to_send=frames), meanwhile())

    asyncio.run(scenario())
    assert gate.state == "sleeping"


def test_a_phrase_heard_while_another_is_checked_is_not_lost() -> None:
    """Noah 2026-09-25: "manchmal, wenn ich sage, Ace, wach auf, wacht er nicht auf" — while Whisper checked a
    noise, his phrase used to be dropped. Now the newest waiting utterance is checked right after."""
    import time as _time

    calls: list[int] = []

    def slow(pcm: np.ndarray) -> str:
        calls.append(len(pcm))
        _time.sleep(0.15)
        return "Musik" if len(calls) == 1 else "Ace, wach auf."

    gate = WakeGate(NeverDetector(), spotter=_spotter())
    gate.transcribe = slow
    frames = [_audio("1" * 30), _audio("0" * 20), _audio("1" * 30), _audio("0" * 20), SleepFrame(0.6)]
    asyncio.run(run_test(gate, frames_to_send=frames))
    assert len(calls) == 2 and gate.state == "awake"


def test_a_failed_check_still_checks_the_waiting_phrase() -> None:
    """Codex 28.11: the first check broke while Noah's „wach auf“ waited — it used to stay unchecked."""
    import time as _time

    calls: list[int] = []

    def flaky(pcm: np.ndarray) -> str:
        calls.append(len(pcm))
        _time.sleep(0.15)
        if len(calls) == 1:
            raise RuntimeError("Whisper kurz weg")
        return "Ace, wach auf."

    gate = WakeGate(NeverDetector(), spotter=_spotter())
    gate.transcribe = flaky
    frames = [_audio("1" * 30), _audio("0" * 20), _audio("1" * 30), _audio("0" * 20), SleepFrame(0.6)]
    asyncio.run(run_test(gate, frames_to_send=frames))
    assert len(calls) == 2 and gate.state == "awake"
