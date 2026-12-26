"""Codex M3 review fixes: stale confirmations, provider failover, Edge dropping mid-sentence, origin check."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.brain import AceBrain, ProviderUnavailable, VoiceLLM
from ace_desktop.voice.tts import AceTTSService, Breaker
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import Router
from api_on_config import api_on_config
from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame
from pipecat.tests.utils import run_test

CONFIG = api_on_config()


class Outcome:
    ok, status, result, error = True, "ok", "ok", None


def _capture(brain: AceBrain) -> list[Any]:
    pushed: list[Any] = []

    async def push(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    brain.push_frame = push  # type: ignore[method-assign]
    return pushed


def test_a_job_finishing_after_a_barge_in_stays_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    release = threading.Event()

    def slow(kernel: Any, text: str, ctx: Any = None) -> Any:
        release.wait(5)
        return [Outcome()]

    monkeypatch.setattr(brain_mod.assistant, "handle_text", slow)

    async def on_sleep(reason: str) -> None: ...

    brain = AceBrain(kernel=object(), llm_stream=None, on_sleep=on_sleep)
    pushed = _capture(brain)
    monkeypatch.setattr(brain, "broadcast_interruption", lambda: asyncio.sleep(0))

    async def scenario() -> None:
        await brain._on_transcript("Öffne YouTube")
        from pipecat.frames.frames import VADUserStartedSpeakingFrame
        from pipecat.processors.frame_processor import FrameDirection

        brain._bot_speaking = True
        await brain.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        release.set()
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    said = [f.text for f in pushed if isinstance(f, TTSSpeakFrame)]
    assert said == []  # no stale "Erledigt." over the new conversation
    assert any(getattr(f, "message", {}).get("type") == "reflex" for f in pushed)  # but logged


def _router() -> Router:
    return Router(
        load_providers(CONFIG / "providers.yaml"), load_models(CONFIG / "models.yaml"), host="desktop"
    )


class FakeClaude:
    async def ask(self, text: str) -> AsyncIterator[str]:
        yield "Claude."


def test_timeout_before_first_word_fails_over_for_this_answer_only(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = VoiceLLM(_router(), key=lambda name: "x", soul="p", claude=FakeClaude())
    tried: list[str] = []

    async def flaky(self: Any, route: Any, messages: Any, *_: Any) -> AsyncIterator[str]:
        tried.append(route.provider)
        raise ProviderUnavailable("TimeoutError")
        yield ""  # pragma: no cover

    monkeypatch.setattr(VoiceLLM, "_http", flaky)

    async def collect() -> str:
        return "".join([p async for p in llm.stream([{"role": "user", "content": "Hallo"}])])

    assert asyncio.run(collect()) == "Claude."
    free = ["groq", "gemini_free", "cerebras"]
    assert tried == free
    assert llm.refused == set()  # temporary: next answer tries the free tiers again
    assert asyncio.run(collect()) == "Claude." and tried == free + free


def test_failure_after_text_started_is_not_spliced(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = VoiceLLM(_router(), key=lambda name: "x", soul="p", claude=FakeClaude())

    async def half(self: Any, route: Any, messages: Any, *_: Any) -> AsyncIterator[str]:
        yield "Die Antwort"
        raise ProviderUnavailable("connection reset")

    monkeypatch.setattr(VoiceLLM, "_http", half)

    async def collect() -> str:
        return "".join([p async for p in llm.stream([{"role": "user", "content": "Hallo"}])])

    with pytest.raises(ProviderUnavailable):
        asyncio.run(collect())


class FakePiper:
    class config:  # noqa: N801
        sample_rate = 16_000

    def synthesize(self, text: str) -> list[Any]:
        return [type("Chunk", (), {"audio_int16_bytes": b"\x05\x00" * 8000})]


def test_edge_dropping_mid_sentence_is_respoken_by_piper() -> None:
    async def breaks(text: str, voice: str) -> AsyncIterator[bytes]:
        yield b"\x01\x00" * 2400
        raise ConnectionError("websocket closed")

    service = AceTTSService(
        piper_model=Path("x"), edge=breaks, piper_voice=FakePiper(), breaker=Breaker(failures=5)
    )
    down, _ = asyncio.run(run_test(service, frames_to_send=[TTSSpeakFrame("Ein ganzer Satz.")]))
    audio = b"".join(f.audio for f in down if isinstance(f, TTSAudioRawFrame))
    assert b"\x05\x00" in audio  # Piper spoke the sentence
    assert service.last_engine == "piper" and service.breaker._failures == 1


def test_api_requires_exact_origin_and_token() -> None:
    from ace_desktop.voice.server import VoiceServer

    server = VoiceServer.__new__(VoiceServer)  # no kernel/models needed for the check
    server.origin, server.token = "http://127.0.0.1:8766", "t0k3n"

    def req(headers: dict[str, str]) -> Any:
        return type("Req", (), {"headers": headers})()

    assert server._authorized(req({"Origin": "http://127.0.0.1:8766", "X-Ace-Token": "t0k3n"}))
    assert not server._authorized(req({"X-Ace-Token": "t0k3n"}))  # no Origin: not a browser page of ours
    assert not server._authorized(req({"Origin": "https://evil.example", "X-Ace-Token": "t0k3n"}))
    assert not server._authorized(req({"Origin": "http://127.0.0.1:8766", "X-Ace-Token": "falsch"}))


def test_the_stop_hotkey_sets_the_kill_switch_audits_it_and_silences_ace(tmp_path: Path) -> None:
    """PLAN §12 / plan audit 1.57 (2026-10-12): Not-Aus by hotkey, next to „Ace stopp“ and Telegram /stop."""
    from ace_desktop.voice.server import HOTKEY_STOP_REASON, VoiceServer

    class Kill:
        reason = ""

        def trigger(self, reason: str) -> None:
            self.reason = reason

    class Audit:
        def __init__(self) -> None:
            self.lines: list[dict[str, Any]] = []

        def append(self, **kw: Any) -> None:
            self.lines.append(kw)

    class Brain:
        stopped = False

        async def stop_now(self) -> None:
            self.stopped = True

    server = VoiceServer.__new__(VoiceServer)
    server.origin, server.token = "http://127.0.0.1:8766", "t0k3n"
    server.kernel = type("K", (), {"killswitch": Kill(), "audit": Audit()})()
    server._brain = Brain()

    def req(token: str) -> Any:
        return type("Req", (), {"headers": {"Origin": "http://127.0.0.1:8766", "X-Ace-Token": token}})()

    refused = asyncio.run(server.stop(req("falsch")))
    assert refused.status == 403 and server.kernel.killswitch.reason == ""
    answer = asyncio.run(server.stop(req("t0k3n")))
    assert answer.status == 200
    assert server.kernel.killswitch.reason == HOTKEY_STOP_REASON
    assert server.kernel.audit.lines[0]["kind"] == "killswitch.triggered"
    assert server._brain.stopped

    class BrokenAudit:
        def append(self, **kw: Any) -> None:
            raise OSError("Platte voll")

    server.kernel = type("K", (), {"killswitch": Kill(), "audit": BrokenAudit()})()
    server._brain = Brain()
    with pytest.raises(OSError):
        asyncio.run(server.stop(req("t0k3n")))
    assert server.kernel.killswitch.reason == HOTKEY_STOP_REASON  # stopped first …
    assert server._brain.stopped


def test_the_sleep_button_silences_ace_at_once(tmp_path: Path) -> None:
    """Noah 2026-11-01: „ich drücke auf den Schlafenknopf, redet er weiter“."""
    from ace_desktop.voice.server import VoiceServer

    steps: list[str] = []

    class Gate:
        async def sleep(self, reason: str, *, confirm: bool = False) -> None:
            steps.append("schläft")

    class Brain:
        async def stop_now(self) -> None:
            steps.append("still")

    server = VoiceServer.__new__(VoiceServer)
    server.origin, server.token = "http://127.0.0.1:8766", "t0k3n"
    server._brain, server._session = Brain(), (None, None, Gate())
    request = type("Req", (), {"headers": {"Origin": "http://127.0.0.1:8766", "X-Ace-Token": "t0k3n"}})()
    assert asyncio.run(server.sleep(request)).status == 200
    assert steps == ["schläft", "still"]
