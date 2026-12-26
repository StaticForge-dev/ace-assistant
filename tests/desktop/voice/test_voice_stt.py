"""Groq in front of local Whisper (2026-09-22): Privat-Modus stays local, a cloud failure loses nothing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

import pytest
from ace_desktop.voice import stt as stt_mod
from ace_desktop.voice.stt import AceSTTService, CloudExhausted, CloudRefused, pcm_to_wav
from pipecat.frames.frames import Frame, TranscriptionFrame


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 9, 22, 20, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _service(
    monkeypatch: pytest.MonkeyPatch,
    transcribe: Any,
    *,
    allowed: bool = True,
    key: str | None = "gsk-test",
    clock: Clock | None = None,
) -> tuple[AceSTTService, list[bytes]]:
    """The real class without loading the Whisper model: local transcription is replaced by a recorder."""
    local_calls: list[bytes] = []

    async def local(self: Any, audio: bytes) -> AsyncGenerator[Frame]:
        local_calls.append(audio)
        yield TranscriptionFrame("lokal verstanden", "noah", "2026-09-22T20:00:00.000Z", None)

    monkeypatch.setattr(stt_mod.WhisperSTTService, "run_stt", local)
    service = object.__new__(AceSTTService)
    service._key = lambda name: key if name == "GROQ_API_KEY" else None  # noqa: SLF001
    service._cloud_allowed = lambda: allowed  # noqa: SLF001
    service._now = clock or Clock()  # noqa: SLF001
    service._transcribe = transcribe  # noqa: SLF001
    service._refused_until = None  # noqa: SLF001
    service._paused_until = None  # noqa: SLF001
    service._user_id = "noah"  # noqa: SLF001
    service.last_engine = "local"

    async def handled(*args: Any) -> None:
        pass

    service._handle_transcription = handled  # type: ignore[method-assign]  # noqa: SLF001
    return service, local_calls


def _texts(service: AceSTTService, audio: bytes = b"\x00\x00" * 1600) -> list[str]:
    async def collect() -> list[str]:
        return [f.text async for f in service.run_stt(audio) if isinstance(f, TranscriptionFrame)]

    return asyncio.run(collect())


def test_groq_understands_when_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def groq(key: str, pcm: bytes) -> str:
        return "Öffne TradingView"

    service, local = _service(monkeypatch, groq)
    assert _texts(service) == ["Öffne TradingView"]
    assert local == [] and service.last_engine == "groq"


def test_privat_modus_never_sends_audio_to_groq(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[bytes] = []

    async def groq(key: str, pcm: bytes) -> str:
        sent.append(pcm)
        return "nie"

    service, local = _service(monkeypatch, groq, allowed=False)
    assert _texts(service) == ["lokal verstanden"]
    assert sent == [] and len(local) == 1


def test_without_a_key_everything_stays_local(monkeypatch: pytest.MonkeyPatch) -> None:
    async def groq(key: str, pcm: bytes) -> str:
        raise AssertionError("ohne Schlüssel nie aufrufen")

    service, _ = _service(monkeypatch, groq, key=None)
    assert _texts(service) == ["lokal verstanden"]


def test_a_cloud_failure_falls_back_for_that_sentence_only(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    async def flaky(key: str, pcm: bytes) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("Groq zu langsam")
        return "wieder da"

    service, local = _service(monkeypatch, flaky)
    assert _texts(service) == ["lokal verstanden"]  # not lost
    assert _texts(service) == ["wieder da"]  # next sentence tries Groq again
    assert len(local) == 1


def test_a_refused_account_stops_trying_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    async def refused(key: str, pcm: bytes) -> str:
        calls["n"] += 1
        raise CloudRefused("Groq antwortet 401")

    service, _ = _service(monkeypatch, refused)
    assert _texts(service) == ["lokal verstanden"]
    assert _texts(service) == ["lokal verstanden"]
    assert calls["n"] == 1


def test_a_spent_day_pauses_groq_until_the_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = Clock()
    calls = {"n": 0}

    async def exhausted(key: str, pcm: bytes) -> str:
        calls["n"] += 1
        if clock.now.day == 22:
            raise CloudExhausted("Groq-Tageskontingent leer")
        return "neuer Tag"

    service, _ = _service(monkeypatch, exhausted, clock=clock)
    assert _texts(service) == ["lokal verstanden"]
    assert _texts(service) == ["lokal verstanden"] and calls["n"] == 1
    clock.now = datetime(2026, 9, 23, 8, 1, tzinfo=UTC)
    assert _texts(service) == ["neuer Tag"]


def test_audio_is_sent_as_a_proper_wav() -> None:
    wav = pcm_to_wav(b"\x01\x00" * 16000)
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and len(wav) == 44 + 32000


def test_an_empty_groq_answer_is_heard_again_locally(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex review 2026-09-24: an empty (but successful) Groq answer ended the turn — Noah's sentence was
    gone. Now the local model listens too."""

    async def groq(key: str, pcm: bytes) -> str:
        return ""

    service, local = _service(monkeypatch, groq)
    assert _texts(service) == ["lokal verstanden"]
    assert len(local) == 1 and service.last_engine == "local"


def test_every_cloud_try_is_counted_for_the_health_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """18.11.: the local fallback was unseen — each Groq try is noted (health.stt_fallback tells Noah)."""
    from collections import deque

    monkeypatch.setattr(stt_mod, "CLOUD_TRIES", deque(maxlen=10))
    monkeypatch.setattr(stt_mod, "REFUSED", set())
    answers: list[Any] = [TimeoutError("zu langsam"), "", "Hallo Ace"]

    async def groq(key: str, pcm: bytes) -> str:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return str(answer)

    service, _ = _service(monkeypatch, groq)
    for _ in range(3):
        _texts(service)
    assert list(stt_mod.CLOUD_TRIES) == [False, False, True]

    async def refused(key: str, pcm: bytes) -> str:
        raise CloudRefused("Groq antwortet 401")

    service, _ = _service(monkeypatch, refused)
    _texts(service)
    assert stt_mod.REFUSED == {"groq"}


@pytest.mark.parametrize("cloud", [True, False])
def test_every_transcript_is_final_so_the_turn_ends_without_the_default_wait(
    monkeypatch: pytest.MonkeyPatch, cloud: bool
) -> None:
    """20.11.: without ``finalized`` pipecat's turn-stop waited until speech end + 1.0 s although the text had
    arrived after ~0.4 s — Groq and the local fallback both deliver one whole, final transcript."""

    async def groq(key: str, audio: bytes) -> str:
        return "Schlaf ein"

    service, _ = _service(monkeypatch, groq, allowed=cloud)

    async def collect() -> list[TranscriptionFrame]:
        return [f async for f in service.run_stt(b"\x00\x00" * 1600) if isinstance(f, TranscriptionFrame)]

    frames = asyncio.run(collect())
    assert frames and all(f.finalized for f in frames)


def test_the_last_utterances_are_kept_with_their_measurements(tmp_path: Any) -> None:
    import numpy as np
    from ace_desktop.voice.stt import KEEP_UTTERANCES, keep_utterance

    tone = (np.sin(np.arange(16_000) / 5) * 8000).astype(np.int16)
    holey = tone.copy()
    holey[4000:4400] = 0  # 25 ms of lost frames inside the sentence
    clean = keep_utterance(tmp_path, tone.tobytes(), now=1)
    gap = keep_utterance(tmp_path, holey.tobytes(), now=2)
    assert clean.name.endswith("_h0.wav") and gap.name.endswith("_h1.wav")
    assert "_p799" in clean.name  # peak of the tone, rounded
    for n in range(3, 3 + KEEP_UTTERANCES + 2):
        keep_utterance(tmp_path, tone.tobytes(), now=n)
    assert len(list(tmp_path.glob("*.wav"))) == KEEP_UTTERANCES  # the oldest go
