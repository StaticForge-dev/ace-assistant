"""Codex round 28 part 2 (voice server, M3): permission per sentence, no wake on Ace's own voice, a crashed
pipeline is taken out and said, models load beside the loop — and an expiring provider review is told."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from ace_desktop import health
from ace_desktop.voice import gate as gate_mod
from ace_desktop.voice import server as server_mod
from ace_desktop.voice.gate import WakeGate
from ace_desktop.voice.server import VoiceServer
from ace_desktop.voice.tts import AceTTSService
from pipecat.frames.frames import BotSpeakingFrame, InputAudioRawFrame, TTSAudioRawFrame, TTSSpeakFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.tests.utils import run_test


class Piper:
    class config:  # noqa: N801 — mirrors piper.PiperVoice.config
        sample_rate = 16_000

    def synthesize(self, text: str) -> list[Any]:
        return [type("Chunk", (), {"audio_int16_bytes": b"\x05\x00" * 1600})]


def test_a_provider_revoked_mid_session_never_hears_the_next_sentence() -> None:  # 28.04
    edge_calls: list[str] = []

    async def edge(text: str, voice: str) -> AsyncIterator[bytes]:
        edge_calls.append(text)
        yield b"\x02\x00" * 2400

    allowed = {"edge_tts"}

    def speak(text: str) -> bytes:  # one service per run: pipecat binds it to that run's loop
        service = AceTTSService(
            piper_model=Path("unused"), edge=edge, piper_voice=Piper(), sensitive=lambda: False,
            may_hear=lambda provider, data_class: provider in allowed and data_class == "personal",
        )  # fmt: skip
        down, _ = asyncio.run(run_test(service, frames_to_send=[TTSSpeakFrame(text)]))
        return b"".join(f.audio for f in down if isinstance(f, TTSAudioRawFrame))

    assert b"\x02\x00" in speak("Erster Satz.") and edge_calls == ["Erster Satz."]
    allowed.clear()
    assert b"\x05\x00" in speak("Zweiter Satz.") and edge_calls == ["Erster Satz."]


class AlwaysWake:
    """Every frame „sounds like“ the wake word — e.g. Ace himself reading out „Hey Jarvis“."""

    def __init__(self) -> None:
        self.calls, self.resets = 0, 0

    def detected(self, pcm: Any) -> bool:
        self.calls += 1
        return True

    def reset(self) -> None:
        self.resets += 1


def test_own_voice_and_its_echo_never_wake_the_sleeping_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # 28.10
    async def no_bookkeeping(self: Any, frame: Any, direction: Any) -> None:
        return None

    monkeypatch.setattr(FrameProcessor, "process_frame", no_bookkeeping)  # the gate's own logic only
    now = [100.0]
    detector = AlwaysWake()
    gate = WakeGate(detector, clock=lambda: now[0])
    pushed: list[Any] = []

    async def push(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    gate.push_frame = push  # type: ignore[method-assign]
    audio = InputAudioRawFrame(audio=np.zeros(320, np.int16).tobytes(), sample_rate=16_000, num_channels=1)

    async def scenario() -> None:
        await gate.process_frame(BotSpeakingFrame(), FrameDirection.UPSTREAM)  # Ace speaks while asleep
        assert detector.resets == 1  # half-heard audio before never joins his echo
        await gate.process_frame(audio, FrameDirection.DOWNSTREAM)
        now[0] += gate_mod.ECHO_TAIL_SECS - 0.1  # his echo is still in the room
        await gate.process_frame(audio, FrameDirection.DOWNSTREAM)
        assert gate.state == "sleeping" and detector.calls == 0
        now[0] += 0.2
        await gate.process_frame(audio, FrameDirection.DOWNSTREAM)
        assert gate.state == "awake" and detector.calls == 1

    asyncio.run(scenario())


def _bare_server() -> Any:
    """Only the session bookkeeping, no services."""
    server = VoiceServer.__new__(VoiceServer)
    server._session = None
    server._session_lock = asyncio.Lock()
    server._crashes = []
    server.toasts = []  # type: ignore[attr-defined]

    async def toast(text: str) -> None:
        server.toasts.append(text)  # type: ignore[attr-defined]

    server._announce_in_hud = toast  # type: ignore[method-assign]
    return server


class Connection:
    def __init__(self) -> None:
        self.disconnected = False

    async def disconnect(self) -> None:
        self.disconnected = True


def test_a_pipeline_that_crashes_while_loading_is_taken_out_and_said() -> None:  # 28.05 + 28.08
    server = _bare_server()
    threads: list[str] = []

    def parts() -> Any:
        threads.append(threading.current_thread().name)
        raise RuntimeError("Whisper-Modell fehlt")

    server._voice_parts = parts

    async def main() -> None:
        connection = Connection()
        task = asyncio.create_task(server._run_pipeline(connection, object()))
        server._session = (connection, task, object())
        await task  # never raises: logged, taken out, said
        assert server._session is None and connection.disconnected  # the HUD sees it drop and reconnects
        assert threads and threads[0] != threading.main_thread().name  # models load beside the loop
        assert server.toasts == ["Meine Stimme ist abgestürzt — ich verbinde neu."]

    asyncio.run(main())
    assert len(server._crashes) == 1


def test_a_newer_session_is_not_taken_out_by_the_old_crash() -> None:  # 28.05
    server = _bare_server()

    def parts() -> Any:
        raise RuntimeError("kaputt")

    server._voice_parts = parts
    newer = (Connection(), None, object())

    async def main() -> None:
        server._session = newer
        await server._run_pipeline(Connection(), object())

    asyncio.run(main())
    assert server._session is newer


def test_crashes_in_a_row_are_bounded() -> None:  # 28.05
    server = _bare_server()
    server._authorized = lambda _request: True

    class Request:
        async def json(self) -> dict[str, str]:
            return {"sdp": "x", "type": "offer"}

    server._crashes = [server_mod.time.monotonic()] * server_mod.MAX_CRASHES
    response = asyncio.run(server.offer(Request()))  # type: ignore[arg-type]
    assert response.status == 503  # no model reload every 5 s for ever
    server._crashes = [server_mod.time.monotonic() - server_mod.CRASH_WINDOW_S - 1] * server_mod.MAX_CRASHES
    assert server._recent_crashes() == 0  # after the window it tries again


def test_a_new_offer_cancelling_the_pipeline_is_no_crash() -> None:  # 28.05
    server = _bare_server()

    async def pipeline(connection: Any, gate: Any) -> None:
        await asyncio.Event().wait()

    server._pipeline = pipeline

    async def main() -> None:
        task = asyncio.create_task(server._run_pipeline(Connection(), object()))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(main())
    assert server._crashes == [] and server.toasts == []


def test_an_expiring_provider_review_is_told_a_week_ahead(tmp_path: Path) -> None:
    path = tmp_path / "providers.yaml"
    path.write_text(
        "version: 1\nproviders:\n"
        "  claude_cli: {kind: cli, hosts: [desktop], allowed_data_classes: [public], review_by: 2026-12-13}\n"
        "  groq: {kind: api, hosts: [desktop], allowed_data_classes: [public], review_by: 2026-12-13}\n"
        "  piper: {kind: tts, hosts: [desktop], allowed_data_classes: [public], review_by: 2027-09-13}\n",
        "utf-8",
    )
    assert health.provider_reviews(path, today=date(2026, 12, 1)) is None
    soon = health.provider_reviews(path, today=date(2026, 12, 6))
    assert soon is not None and "13.12." in soon and "claude_cli, groq" in soon and "piper" not in soon
    gone = health.provider_reviews(path, today=date(2026, 12, 14))
    assert gone is not None and "abgelaufen" in gone
    assert "providers" in health.checks(None)


def test_a_broken_wake_model_counts_toward_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:  # Codex r1
    import sys
    import types

    module = types.ModuleType("pipecat.transports.smallwebrtc.connection")

    class Conn(Connection):
        async def initialize(self, **_: Any) -> None:
            return None

        def get_answer(self) -> dict[str, str]:
            return {"sdp": "a", "type": "answer"}

    module.SmallWebRTCConnection = Conn  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pipecat.transports.smallwebrtc.connection", module)
    server = _bare_server()
    server._authorized = lambda _request: True

    def broken_gate() -> Any:
        raise RuntimeError("Weckmodell kaputt")

    server._gate = broken_gate

    class Request:
        async def json(self) -> dict[str, str]:
            return {"sdp": "x", "type": "offer"}

    with pytest.raises(RuntimeError):
        asyncio.run(server.offer(Request()))  # type: ignore[arg-type]
    assert len(server._crashes) == 1 and server._session is None
    assert server.toasts == ["Meine Stimme ist abgestürzt — ich verbinde neu."]  # said, as for a pipeline


def test_a_check_running_when_ace_starts_talking_never_wakes_him(
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # Codex r1
    async def no_bookkeeping(self: Any, frame: Any, direction: Any) -> None:
        return None

    monkeypatch.setattr(FrameProcessor, "process_frame", no_bookkeeping)
    gate = WakeGate(AlwaysWake())
    release = threading.Event()

    def transcribe(segment: Any) -> str:
        release.wait(5)
        return "Ace, wach auf"

    gate.transcribe = transcribe

    async def push(frame: Any, direction: Any = None) -> None:
        return None

    gate.push_frame = push  # type: ignore[method-assign]

    async def scenario() -> None:
        check = asyncio.create_task(gate._check_phrase(np.zeros(16_000, np.int16)))
        await asyncio.sleep(0.05)  # Whisper is busy with a piece heard before …
        await gate.process_frame(BotSpeakingFrame(), FrameDirection.UPSTREAM)  # … Ace starts talking
        release.set()
        await check
        assert gate.state == "sleeping"

    asyncio.run(scenario())


def test_every_due_provider_date_is_named(tmp_path: Path) -> None:  # Codex r1
    path = tmp_path / "providers.yaml"
    path.write_text(
        "version: 1\nproviders:\n"
        "  old: {kind: tts, hosts: [desktop], allowed_data_classes: [public], review_by: 2026-11-01}\n"
        "  brain: {kind: cli, hosts: [desktop], allowed_data_classes: [public], review_by: 2026-12-13}\n",
        "utf-8",
    )
    text = health.provider_reviews(path, today=date(2026, 12, 8))
    assert text is not None and "old (abgelaufen)" in text and "brain (bis 13.12.)" in text
