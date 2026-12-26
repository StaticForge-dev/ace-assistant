"""Wake word (sleep mode): "hey jarvis" wakes, normal speech and silence do not — fully offline."""

from __future__ import annotations

import io
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from ace_desktop.voice import assets
from ace_desktop.voice.wakeword import CHUNK, SAMPLE_RATE, WakeWordDetector

needs_models = pytest.mark.skipif(bool(assets.missing()), reason="run `ace voice models` first")


@pytest.fixture(scope="module")
def speak():  # noqa: ANN201 — returns a callable
    import soxr
    from piper import PiperVoice

    voice = PiperVoice.load(str(assets.models_dir() / "piper" / "de_DE-thorsten-medium.onnx"))

    def _speak(text: str) -> np.ndarray:
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as out:
            voice.synthesize_wav(text, out)
        buffer.seek(0)
        with wave.open(buffer) as audio:
            rate, pcm = audio.getframerate(), np.frombuffer(audio.readframes(audio.getnframes()), np.int16)
        silence = np.zeros(SAMPLE_RATE, np.int16)
        return np.concatenate((silence, soxr.resample(pcm, rate, SAMPLE_RATE).astype(np.int16), silence))

    return _speak


@pytest.fixture(scope="module")
def detector() -> WakeWordDetector:
    return WakeWordDetector(assets.models_dir() / "wakeword")


def _stream(detector: WakeWordDetector, audio: np.ndarray, piece: int = 320) -> bool:
    detector.reset()
    return any(detector.detected(audio[i : i + piece]) for i in range(0, len(audio), piece))


FIXTURE = Path(__file__).parent / "fixtures" / "hey_jarvis_16k.wav"  # Edge en-US voice, deterministic


def _fixture() -> np.ndarray:
    with wave.open(str(FIXTURE)) as audio:
        pcm = np.frombuffer(audio.readframes(audio.getnframes()), np.int16)
    silence = np.zeros(SAMPLE_RATE, np.int16)
    return np.concatenate((silence, pcm, silence))


@needs_models
def test_recorded_wake_phrase_wakes(detector: WakeWordDetector) -> None:
    assert _stream(detector, _fixture())


@needs_models
def test_english_pronunciation_wakes_reliably(detector: WakeWordDetector, speak) -> None:  # noqa: ANN001
    """Piper varies every synthesis; "Dschaarwis" (English J) woke 10/10, German "Jarvis" only 3/10. 25.11.:
    2 of 3 failed once in a hook run (~1 in 35 at 90 % per try) — 4 of 7 asks the same, fails ~1 in 370."""
    assert sum(_stream(detector, speak("Hey Dschaarwis.")) for _ in range(7)) >= 4


@needs_models
@pytest.mark.parametrize(
    "text", ["Öffne YouTube und Twitch.", "Was passiert gerade in Deutschland?", "Hey, wie geht's?"]
)
def test_normal_speech_does_not_wake(detector: WakeWordDetector, speak, text: str) -> None:  # noqa: ANN001
    assert not _stream(detector, speak(text))


@needs_models
def test_silence_and_odd_chunk_sizes(detector: WakeWordDetector) -> None:
    detector.reset()
    assert detector.process(np.zeros(CHUNK - 1, np.int16)) == 0.0  # incomplete chunk: nothing scored yet
    assert not _stream(detector, np.zeros(SAMPLE_RATE * 3, np.int16), piece=777)


@needs_models
def test_one_utterance_fires_once(detector: WakeWordDetector) -> None:
    audio = _fixture()
    detector.reset()
    hits = sum(detector.detected(audio[i : i + 320]) for i in range(0, len(audio), 320))
    assert hits == 1


@needs_models
def test_acceptance_harness_counts_hits_and_false_triggers(speak: Any) -> None:
    """M7: the PLAN §9 acceptance (≥ 19/20, < 1/h) measured the way the live sleep mode listens."""
    from ace_desktop.voice.wakeword_eval import evaluate

    fixture = Path(__file__).parent / "fixtures" / "hey_jarvis_16k.wav"
    with wave.open(str(fixture)) as audio:
        jarvis = np.frombuffer(audio.readframes(audio.getnframes()), np.int16)
    talk = speak("Heute schauen wir uns die Zahlen an und dann gehen wir einkaufen.")
    report = evaluate(
        lambda: WakeWordDetector(assets.models_dir() / "wakeword"),
        [(f"clip{i}", jarvis) for i in range(20)],
        [("talk", np.tile(talk, 3))],
    )
    assert report.hits == 20 and report.false_triggers == []
    assert not report.passed  # far less than one hour of negative audio: not an acceptance yet
    assert "Treffer: 20/20" in report.text()
