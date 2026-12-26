"""Edge outage → Piper speaks automatically (M3 acceptance), through the real TTS service and Piper voice."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from ace_desktop.voice import assets
from ace_desktop.voice.tts import AceTTSService, Breaker
from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame
from pipecat.tests.utils import run_test

needs_models = pytest.mark.skipif(bool(assets.missing()), reason="run `ace voice models` first")
PIPER = assets.models_dir() / "piper" / "de_DE-thorsten-medium.onnx"


async def dead_edge(text: str, voice: str) -> AsyncIterator[bytes]:
    raise ConnectionError("speech.platform.bing.com unreachable")
    yield b""  # pragma: no cover


@needs_models
def test_edge_down_piper_speaks_every_sentence_and_the_breaker_opens() -> None:
    service = AceTTSService(piper_model=PIPER, edge=dead_edge, breaker=Breaker(failures=2, cooldown_s=60))
    down, _ = asyncio.run(
        run_test(service, frames_to_send=[TTSSpeakFrame("Erledigt."), TTSSpeakFrame("Es ist 18 Uhr.")])
    )
    audio = [f for f in down if isinstance(f, TTSAudioRawFrame)]
    assert audio and sum(len(f.audio) for f in audio) > 16_000  # real speech, not silence placeholders
    assert service.last_engine == "piper"
    assert service.breaker.open  # after two failures Edge is not even tried for a minute


class _Blink(Exception):
    status = 429


@pytest.mark.skipif(not PIPER.exists(), reason="needs the local Piper voice")
def test_a_rate_limit_blink_is_retried_once_before_the_voice_changes() -> None:
    """Noah 16.12.: the voice changed mid-answer after a short ElevenLabs error — one retry keeps it."""
    from ace_desktop.voice import tts as tts_mod

    calls: list[str] = []

    def flaky(text: str) -> AsyncIterator[bytes]:
        calls.append(text)

        async def gen() -> AsyncIterator[bytes]:
            if len(calls) == 1:
                raise _Blink()
            yield b"\x01\x02"

        return gen()

    tts_mod.RETRY_AFTER_S, saved = 0.0, tts_mod.RETRY_AFTER_S
    try:
        service = AceTTSService(piper_model=PIPER, edge=dead_edge)
        voice = tts_mod.OnlineVoice("eleven", flaky, 24_000, 2.0)
        source = asyncio.run(service._online_source(voice, "Hallo."))
        assert source is not None and len(calls) == 2  # retried, got audio, voice kept
        assert not voice.breaker.open

        calls.clear()
        always = tts_mod.OnlineVoice("eleven", lambda text: flaky_dead(), 24_000, 2.0)
        assert asyncio.run(service._online_source(always, "Hallo.")) is None  # falls back after the retry
    finally:
        tts_mod.RETRY_AFTER_S = saved


def flaky_dead() -> AsyncIterator[bytes]:
    async def gen() -> AsyncIterator[bytes]:
        raise _Blink()
        yield b""  # pragma: no cover

    return gen()
