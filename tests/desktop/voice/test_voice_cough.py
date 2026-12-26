"""1.26 / PLAN §9: a synthetic cough or a short "mhm" never starts barge-in — real Silero VAD + server values.

Scope (said exactly): the VAD stage — the only producer of the frame that starts a barge-in. Audio fixtures
(deterministic; a recorded real cough stays in the headset acceptance): the Edge-TTS phrase of the wake-word
test is real speech; a cough is
synthesised (broadband noise burst, fast attack, ~250 ms decay) and a short speech fragment (180 ms of the
same phrase) stands for a "mhm". Barge-in only starts on VAD SPEAKING, which needs start_secs of speech.
"""

from __future__ import annotations

import asyncio
import wave
from pathlib import Path

import numpy as np
import pytest
from ace_desktop.voice.server import VAD_START_SECS, VAD_STOP_SECS
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams, VADState

RATE = 16_000
PHRASE = Path(__file__).parent / "fixtures" / "hey_jarvis_16k.wav"


def _phrase() -> np.ndarray:
    with wave.open(str(PHRASE)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def _speaks(audio: np.ndarray, start_secs: float = VAD_START_SECS) -> bool:
    """Feeds the audio (silence around it) chunk by chunk like the transport; True = VAD reached SPEAKING."""
    silence = np.zeros(RATE // 2, dtype=np.int16)
    pcm = np.concatenate([silence, audio, silence, silence]).tobytes()

    async def run() -> bool:
        vad = SileroVADAnalyzer(params=VADParams(start_secs=start_secs, stop_secs=VAD_STOP_SECS))
        vad.set_sample_rate(RATE)
        step = vad.num_frames_required() * 2
        states = [await vad.analyze_audio(pcm[i : i + step]) for i in range(0, len(pcm) - step + 1, step)]
        return VADState.SPEAKING in states

    return asyncio.run(run())


def _cough(seconds: float = 0.25, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(RATE * seconds)
    envelope = np.minimum(np.arange(n) / (0.01 * RATE), 1.0) * np.exp(-np.arange(n) / (0.07 * RATE))
    noise = np.convolve(
        rng.standard_normal(n), np.ones(4) / 4, mode="same"
    )  # a little low-pass: "huh" not hiss
    return (noise * envelope * 20_000).clip(-32_768, 32_767).astype(np.int16)


@pytest.mark.skipif(not PHRASE.exists(), reason="needs a recorded wake phrase")
def test_real_speech_reaches_speaking() -> None:
    assert _speaks(_phrase())  # control: the fixture and the VAD work at all


def test_a_cough_does_not_start_a_barge_in() -> None:
    assert not _speaks(_cough())
    assert not _speaks(
        np.concatenate([_cough(), np.zeros(RATE // 5, dtype=np.int16), _cough(seed=8)])
    )  # double


@pytest.mark.skipif(not PHRASE.exists(), reason="needs a recorded wake phrase")
def test_a_speech_fragment_shorter_than_start_secs_does_not_start_a_barge_in() -> None:
    phrase = _phrase()
    voiced = np.flatnonzero(np.abs(phrase) > 1000)
    start = int(voiced[0])
    fragment = phrase[start : start + int(RATE * 0.18)]
    assert _speaks(fragment, start_secs=0.05)  # it IS speech: only the 300 ms gate keeps it out
    assert not _speaks(fragment)


def _processor_starts(audio: np.ndarray) -> bool:
    """The real path: the server's VADProcessor turns audio frames into VADUserStartedSpeakingFrame — the
    frame AceBrain treats as barge-in (test_voice_units::test_barge_in_interrupts_while_ace_speaks)."""
    from pipecat.frames.frames import InputAudioRawFrame, VADUserStartedSpeakingFrame
    from pipecat.processors.audio.vad_processor import VADProcessor
    from pipecat.tests.utils import run_test

    silence = np.zeros(RATE // 2, dtype=np.int16)
    pcm = np.concatenate([silence, audio, silence, silence])
    frames = [
        InputAudioRawFrame(audio=pcm[i : i + 320].tobytes(), sample_rate=RATE, num_channels=1)
        for i in range(0, len(pcm) - 319, 320)  # 20 ms frames like the WebRTC transport
    ]
    vad = VADProcessor(
        vad_analyzer=SileroVADAnalyzer(params=VADParams(start_secs=VAD_START_SECS, stop_secs=VAD_STOP_SECS))
    )
    down, up = asyncio.run(run_test(vad, frames_to_send=frames))
    return any(isinstance(f, VADUserStartedSpeakingFrame) for f in [*down, *up])


@pytest.mark.skipif(not PHRASE.exists(), reason="needs a recorded wake phrase")
def test_through_the_vad_processor_only_real_speech_starts_a_turn() -> None:
    phrase = _phrase()
    start = int(np.flatnonzero(np.abs(phrase) > 1000)[0])
    assert _processor_starts(phrase)
    assert not _processor_starts(_cough())
    assert not _processor_starts(phrase[start : start + int(RATE * 0.18)])
