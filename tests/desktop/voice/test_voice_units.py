"""Voice building blocks without audio hardware: noise filter, TTS, wake gate, brain, router."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.gate import WakeGate
from ace_desktop.voice.noise import is_noise
from ace_desktop.voice.tts import AceTTSService, Breaker
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import NoProviderError, Router
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputTransportMessageUrgentFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.tests.utils import SleepFrame, run_test

CONFIG = Path(__file__).resolve().parents[3] / "config"


# --- noise filter ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    ["", " ", "Untertitel im Auftrag des ZDF.", "Vielen Dank!", "das war's", "tschü " * 40, "ja " * 30],
)
def test_whisper_noise_is_dropped(text: str) -> None:
    assert is_noise(text)


@pytest.mark.parametrize("text", ["Öffne YouTube.", "Danke, das war's.", "Wie spät ist es?", "Ace stopp"])
def test_real_sentences_pass(text: str) -> None:
    assert not is_noise(text)


# --- TTS breaker and Piper fallback -------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_breaker_opens_after_failures_and_closes_after_cooldown() -> None:
    clock = Clock()
    breaker = Breaker(failures=2, cooldown_s=60, clock=clock)
    breaker.failure()
    assert not breaker.open
    breaker.failure()
    assert breaker.open
    clock.now = 61
    assert not breaker.open


class FakePiper:
    class config:  # noqa: N801 — mirrors piper.PiperVoice.config
        sample_rate = 16_000

    def synthesize(self, text: str) -> list[Any]:
        chunk = type("Chunk", (), {"audio_int16_bytes": b"\x01\x00" * 1600})
        return [chunk]


def _tts(edge) -> AceTTSService:  # noqa: ANN001
    return AceTTSService(piper_model=Path("unused"), edge=edge, piper_voice=FakePiper(), breaker=Breaker())


def test_edge_timeout_or_error_falls_back_to_piper() -> None:
    async def broken(text: str, voice: str) -> AsyncIterator[bytes]:
        raise ConnectionError("edge down")
        yield b""  # pragma: no cover

    service = _tts(broken)
    assert asyncio.run(service._online_source(service.voices[-1], "Hallo")) is None
    assert service.breaker._failures == 1


def test_private_mode_never_uses_edge() -> None:
    called: list[str] = []

    async def edge(text: str, voice: str) -> AsyncIterator[bytes]:
        called.append(text)
        yield b"\x00\x00"

    service = AceTTSService(
        piper_model=Path("unused"), edge=edge, piper_voice=FakePiper(), private_mode=lambda: True
    )
    assert asyncio.run(service._online_source(service.voices[-1], "geheim")) is None and called == []


def test_edge_sentence_is_cached() -> None:
    calls: list[str] = []

    async def edge(text: str, voice: str) -> AsyncIterator[bytes]:
        calls.append(text)
        yield b"\x01\x00"
        yield b"\x02\x00"

    service = _tts(edge)

    async def drain() -> bytes:
        source = await service._online_source(service.voices[-1], "Erledigt.")
        assert source is not None
        return b"".join([pcm async for pcm in source])

    assert asyncio.run(drain()) == asyncio.run(drain()) == b"\x01\x00\x02\x00"
    assert calls == ["Erledigt."]


# --- wake gate -------------------------------------------------------------------------------------


class FakeDetector:
    def __init__(self, fire_on: int) -> None:
        self.calls, self.fire_on, self.resets = 0, fire_on, 0

    def detected(self, pcm: Any) -> bool:
        self.calls += 1
        return self.calls == self.fire_on

    def reset(self) -> None:
        self.resets += 1


def _audio() -> InputAudioRawFrame:
    return InputAudioRawFrame(audio=np.zeros(320, np.int16).tobytes(), sample_rate=16_000, num_channels=1)


def test_sleeping_gate_swallows_audio_until_the_wake_word() -> None:
    gate = WakeGate(FakeDetector(fire_on=2))
    down, _ = asyncio.run(run_test(gate, frames_to_send=[_audio(), _audio(), _audio()]))
    audio = [f for f in down if isinstance(f, InputAudioRawFrame)]
    states = [f.message["state"] for f in down if isinstance(f, OutputTransportMessageUrgentFrame)]
    assert len(audio) == 1  # only the frame after the wake word passes
    assert states == ["awake"] and gate.state == "awake"


def test_awake_gate_sleeps_after_idle() -> None:
    clock = Clock()
    gate = WakeGate(FakeDetector(fire_on=0), idle_secs=30, clock=clock, start_awake=True)

    async def scenario() -> tuple[Any, Any]:
        clock.now = 31
        return await run_test(gate, frames_to_send=[_audio()])

    down, _ = asyncio.run(scenario())
    assert gate.state == "sleeping"
    assert not [f for f in down if isinstance(f, InputAudioRawFrame)]


# --- brain -----------------------------------------------------------------------------------------


class FakeOutcome:
    def __init__(self, ok: bool = True, result: str = "ok") -> None:
        self.ok, self.status, self.result, self.error = ok, "ok" if ok else "error", result, None


def _brain(monkeypatch: pytest.MonkeyPatch, llm=None, handled=None, turns=False):  # noqa: ANN001, ANN202
    slept: list[str] = []

    async def on_sleep(reason: str) -> None:
        slept.append(reason)

    calls: list[str] = []

    def handle_text(kernel: Any, text: str, ctx: Any = None) -> Any:
        calls.append(text)
        return handled

    monkeypatch.setattr(brain_mod.assistant, "handle_text", handle_text)
    brain = brain_mod.AceBrain(kernel=object(), llm_stream=llm, on_sleep=on_sleep, wait_for_turn_end=turns)
    return brain, calls, slept


def _llm_saying(reply: str, seen: list[str]):  # noqa: ANN202 — records what Ace was asked
    async def llm(messages: list[dict[str, str]], private: bool = False, **_: Any) -> AsyncIterator[str]:
        seen.append(messages[-1]["content"])
        yield reply

    return llm


def _said(frames: Any) -> list[str]:
    return [f.text for f in frames if isinstance(f, TTSSpeakFrame)]


def _transcript(text: str) -> TranscriptionFrame:
    return TranscriptionFrame(text=text, user_id="noah", timestamp="")


def _capturing(brain: Any) -> list[Any]:
    pushed: list[Any] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    brain.push_frame = capture
    return pushed


def test_reflex_command_runs_through_the_kernel_and_is_confirmed(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, calls, _ = _brain(monkeypatch, handled=[FakeOutcome()])
    pushed = _capturing(brain)

    async def scenario() -> None:
        await brain.process_frame(_transcript("Öffne YouTube"), FrameDirection.DOWNSTREAM)
        await asyncio.gather(*brain._jobs)

    asyncio.run(scenario())
    assert calls == ["Öffne YouTube"]
    assert _said(pushed) == ["Erledigt."]
    assert not [f for f in pushed if isinstance(f, TranscriptionFrame)]


def test_pieces_wait_for_the_end_of_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Smart-Turn: "Öffne ... (pause) ... YouTube" is one command, acted on only at the turn end."""
    from pipecat.frames.frames import UserStoppedSpeakingFrame

    brain, calls, _ = _brain(monkeypatch, handled=[FakeOutcome()])
    brain._wait_for_turn_end = True
    pushed = _capturing(brain)

    async def scenario() -> list[str]:
        await brain.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await brain.process_frame(_transcript("Öffne"), FrameDirection.DOWNSTREAM)
        await brain.process_frame(_transcript("Untertitel im Auftrag des ZDF."), FrameDirection.DOWNSTREAM)
        await brain.process_frame(_transcript("YouTube."), FrameDirection.DOWNSTREAM)
        before = list(calls)
        await brain.process_frame(UserStoppedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        await asyncio.gather(*brain._jobs)
        return before

    before = asyncio.run(scenario())
    assert before == []  # nothing happened mid-turn
    assert calls == ["Öffne YouTube."]  # noise piece dropped, pieces joined
    assert _said(pushed) == ["Erledigt."]


def test_a_slow_tool_does_not_block_the_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    import time as _time

    brain, _, _ = _brain(monkeypatch)

    def slow_tool(kernel: Any, text: str, ctx: Any = None) -> Any:
        _time.sleep(1.0)  # e.g. a shell command
        return [FakeOutcome()]

    monkeypatch.setattr(brain_mod.assistant, "handle_text", slow_tool)
    pushed = _capturing(brain)

    async def scenario() -> tuple[float, float]:
        start = _time.perf_counter()
        await brain._on_transcript("Öffne YouTube")
        returned = _time.perf_counter() - start
        brain._bot_speaking = True
        t = _time.perf_counter()
        await brain.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        barge_in = _time.perf_counter() - t
        await asyncio.gather(*brain._jobs)
        return returned, barge_in

    monkeypatch.setattr(brain, "broadcast_interruption", lambda: asyncio.sleep(0))
    returned, barge_in = asyncio.run(scenario())
    assert returned < 0.2 and barge_in < 0.2
    assert _said(pushed) == []
    assert any(getattr(f, "message", {}).get("type") == "reflex" for f in pushed)


def test_noise_never_acts(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, calls, _ = _brain(monkeypatch, handled=[FakeOutcome()])
    down, _ = asyncio.run(run_test(brain, frames_to_send=[_transcript("Untertitel im Auftrag des ZDF.")]))
    assert calls == [] and _said(down) == []


def test_goodbye_puts_ace_to_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, calls, slept = _brain(monkeypatch)
    down, _ = asyncio.run(run_test(brain, frames_to_send=[_transcript("Danke, das war's.")]))
    assert slept == ["goodbye"] and _said(down) == ["Gern."] and calls == []


def test_free_question_goes_to_the_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []

    async def llm(messages: list[dict[str, str]], private: bool = False, **_: Any) -> AsyncIterator[str]:
        seen.append(messages)
        yield "Mir geht es "
        yield "gut."

    brain, calls, _ = _brain(monkeypatch, llm=llm)
    pushed: list[Any] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    brain.push_frame = capture  # type: ignore[method-assign]
    asyncio.run(brain._answer("Wie geht's dir?"))
    assert calls == [] and seen[0][-1] == {"role": "user", "content": "Wie geht's dir?"}
    assert "".join(f.text for f in pushed if type(f).__name__ == "LLMTextFrame") == "Mir geht es gut."
    assert brain._history[-1] == {"role": "assistant", "content": "Mir geht es gut."}


def test_the_first_sentence_goes_out_alone_the_rest_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """Noah 23.11. („abgehackt, KI-mäßig“): sentence by sentence the voice started afresh every time — the
    first goes at once (first audio stays fast), the rest travel together and are spoken in one breath."""
    from ace_desktop.voice import brain as brain_mod

    long = "Das ist ein ziemlich langer Satz, damit die Gruppe irgendwann voll ist und rausgeht. "

    async def llm(messages: list[dict[str, str]], private: bool = False, **_: Any) -> AsyncIterator[str]:
        for piece in ("Klar. ", "Der Code ist E15. ", "Ob er gilt, siehst du im Warenkorb. ", *[long] * 4):
            yield piece

    brain, _, _ = _brain(monkeypatch, llm=llm)
    pushed: list[Any] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    brain.push_frame = capture  # type: ignore[method-assign]
    asyncio.run(brain._answer("Such mir einen Rabattcode."))
    texts = [f.text for f in pushed if type(f).__name__ == "LLMTextFrame"]
    assert texts[0].strip() == "Klar."
    assert texts[1].startswith("Der Code ist E15. Ob er gilt, siehst du im Warenkorb. Das ist")
    assert all(len(t) <= brain_mod.GROUP_CHARS + len(long) for t in texts) and len(texts) >= 3
    assert " ".join(t.strip() for t in texts) == " ".join(
        s.strip() for s in ("Klar.", "Der Code ist E15.", "Ob er gilt, siehst du im Warenkorb.", *[long] * 4)
    )  # nothing lost, nothing glued without a space


def test_a_broken_stream_still_says_the_checked_sentences_it_held(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex r1: sentences waiting in the group must not vanish when the model stream breaks."""

    async def llm(messages: list[dict[str, str]], private: bool = False, **_: Any) -> AsyncIterator[str]:
        yield "Klar. "
        yield "Der Code ist E15. "
        yield "Ob er gilt, siehst du im Warenkorb. "
        raise RuntimeError("Verbindung weg")

    brain, _, _ = _brain(monkeypatch, llm=llm)
    pushed: list[Any] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    brain.push_frame = capture  # type: ignore[method-assign]
    with contextlib.suppress(Exception):
        asyncio.run(brain._answer("Such mir einen Rabattcode."))
    said = " ".join(f.text.strip() for f in pushed if type(f).__name__ == "LLMTextFrame")
    assert said.startswith("Klar. Der Code ist E15. Ob er gilt, siehst du im Warenkorb.")


def test_private_mode_by_voice_reaches_brain_and_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    flags: list[bool] = []

    async def llm(messages: list[dict[str, str]], private: bool = False, **_: Any) -> AsyncIterator[str]:
        flags.append(private)
        yield "Gut."

    brain, calls, _ = _brain(monkeypatch, llm=llm)
    down, _ = asyncio.run(run_test(brain, frames_to_send=[_transcript("Privat-Modus an.")]))
    assert brain.state.private and calls == []
    # honest: the brain is still the (online) Claude subscription — only free services and Edge are off
    assert _said(down) == [
        "Privat-Modus an. Keine Gratis-Dienste und keine Online-Stimme mehr — "
        "Gespräche laufen nur noch über dein Claude-Abo."
    ]

    async def capture(frame: Any, direction: Any = None) -> None:
        pass

    brain.push_frame = capture  # type: ignore[method-assign]
    asyncio.run(brain._answer("Wie geht's?"))
    assert flags == [True]
    asyncio.run(brain.set_private(False))
    assert not brain.state.private


def test_private_mode_routes_only_to_the_subscription_brain() -> None:
    from ace_desktop.voice.brain import VoiceLLM

    class FakeClaude:
        async def ask(self, text: str) -> AsyncIterator[str]:
            yield "lokal"

    router = Router(
        load_providers(CONFIG / "providers.yaml"), load_models(CONFIG / "models.yaml"), host="desktop"
    )
    llm = VoiceLLM(router, key=lambda name: "x", soul="p", claude=FakeClaude())  # every free key present

    async def collect() -> str:
        return "".join([p async for p in llm.stream([{"role": "user", "content": "geheim"}], True)])

    assert asyncio.run(collect()) == "lokal"  # groq/cerebras never asked, although keys exist


def test_dead_llm_is_said_honestly(monkeypatch: pytest.MonkeyPatch) -> None:
    async def llm(messages: list[dict[str, str]], private: bool = False, **_: Any) -> AsyncIterator[str]:
        raise RuntimeError("402 payment required")
        yield ""  # pragma: no cover

    brain, _, _ = _brain(monkeypatch, llm=llm)
    said: list[str] = []

    async def capture(text: str) -> None:
        said.append(text)

    brain._say = capture  # type: ignore[method-assign]
    asyncio.run(brain._answer("Wie geht's?"))
    assert said == ["Mein Gehirn ist gerade nicht erreichbar."]


def test_barge_in_interrupts_while_ace_speaks(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, _, _ = _brain(monkeypatch)
    down, up = asyncio.run(
        run_test(
            brain,
            frames_to_send=[BotStartedSpeakingFrame(), VADUserStartedSpeakingFrame()],
        )
    )
    assert any(isinstance(f, InterruptionFrame) for f in [*down, *up])


def test_a_new_sentence_while_ace_speaks_drops_the_old_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Noah 2026-09-20: Ace answered sentence two while Noah was already on sentence three. A finished
    sentence now cuts the running answer, even when the VAD never saw Noah speak (echo cancellation)."""
    brain, _, _ = _brain(monkeypatch)
    down, up = asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                BotStartedSpeakingFrame(),
                TranscriptionFrame("Wie spät ist es?", "noah", "2026-09-20T21:00:00Z"),
            ],
        )
    )
    assert any(isinstance(f, InterruptionFrame) for f in [*down, *up])


def test_no_interruption_when_ace_is_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, _, _ = _brain(monkeypatch)
    down, up = asyncio.run(run_test(brain, frames_to_send=[VADUserStartedSpeakingFrame()]))
    assert not any(isinstance(f, InterruptionFrame) for f in [*down, *up])


def test_spoken_summary() -> None:
    assert brain_mod.spoken_summary([FakeOutcome()]) == "Erledigt."
    assert brain_mod.spoken_summary([FakeOutcome(result="Es ist 13:05 Uhr.")]) == "Es ist 13:05 Uhr."


# --- router availability ----------------------------------------------------------------------------


def test_router_skips_providers_without_key_but_never_admits_disallowed_ones() -> None:
    router = Router(
        load_providers(CONFIG / "providers.yaml"), load_models(CONFIG / "models.yaml"), host="desktop"
    )
    route = router.route("voice_brain", "personal", available=lambda p: p == "cerebras")
    assert route.provider == "cerebras"
    with pytest.raises(NoProviderError):
        router.route(
            "voice_brain", "sensitive", available=lambda p: p == "gemini_free"
        )  # free tier never sees sensitive content


_ = FrameDirection


def test_the_voice_persona_prefers_the_short_file(tmp_path: Path) -> None:
    """Measured 2026-09-20: the full SOUL.md costs ~2 s per answer, the short one keeps the same tone."""
    (tmp_path / "SOUL.md").write_text("lang " * 300, encoding="utf-8")
    assert brain_mod.load_soul(tmp_path).startswith("lang")  # no short file → the full persona
    (tmp_path / "SOUL_VOICE.md").write_text("kurz", encoding="utf-8")
    assert brain_mod.load_soul(tmp_path) == "kurz"
    assert brain_mod.load_soul(tmp_path / "leer") == "Du bist Ace. Antworte kurz und auf Deutsch."


def test_a_late_transcript_is_answered_at_once_not_one_sentence_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Noah 2026-09-20: "er hängt immer noch einen Satz zurück". The local Whisper needs ~1.5 s, so the
    text arrives AFTER the turn analyser already ended the turn — it must not wait for the next sentence."""
    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Ja.", said), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                UserStoppedSpeakingFrame(),  # turn over — the transcript is still in Whisper
                TranscriptionFrame("Wie wird das Wetter?", "noah", "2026-09-20T21:00:00Z"),
                SleepFrame(brain_mod.LATE_PIECE_S * 2),
            ],
        )
    )
    assert said == ["Wie wird das Wetter?"]  # answered right away, no second sentence needed


def test_two_late_pieces_of_one_turn_are_still_joined(monkeypatch: pytest.MonkeyPatch) -> None:
    """The user-turn frames overtake the transcript, so both pieces arrive after the turn ended. They must
    become ONE sentence — but the wait for a second piece is a quarter second, not a whole sentence."""
    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Gut.", said), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                UserStoppedSpeakingFrame(),
                TranscriptionFrame("Erzähl mir bitte", "noah", "2026-09-20T21:00:00Z"),
                TranscriptionFrame("etwas über deinen Tag", "noah", "2026-09-20T21:00:01Z"),
                SleepFrame(brain_mod.LATE_PIECE_S * 2),
            ],
        )
    )
    assert said == ["Erzähl mir bitte etwas über deinen Tag"]


def test_a_finished_question_is_answered_without_the_turn_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Smart-Turn did not end the turn (it would wait 2.0 s), but Groq's text is a whole question."""
    from pipecat.frames.frames import VADUserStoppedSpeakingFrame

    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Sonnig.", said), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                VADUserStoppedSpeakingFrame(),  # silent; Smart-Turn keeps the turn open
                TranscriptionFrame("Wie wird das Wetter?", "noah", "2026-10-12T13:00:00Z"),
                SleepFrame(brain_mod.QUESTION_PAUSE_S * 2),
            ],
        )
    )
    assert said == ["Wie wird das Wetter?"]


def test_a_sleep_order_does_not_wait_for_the_turn_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """20.11.: „Schlaf ein“ took 2.4 s — Smart-Turn finds a two-word command unfinished and waits its 2.0 s
    fallback. A whole sleep sentence is as finished as a question: the same short pause."""
    from pipecat.frames.frames import VADUserStoppedSpeakingFrame

    brain, _, slept = _brain(monkeypatch, llm=_llm_saying("Ja.", []), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                VADUserStoppedSpeakingFrame(),  # silent; Smart-Turn keeps the turn open
                TranscriptionFrame("Schlaf ein.", "noah", "2026-11-20T21:00:00Z"),
                SleepFrame(brain_mod.QUESTION_PAUSE_S * 2),
            ],
        )
    )
    assert slept == ["goodbye"]


@pytest.mark.parametrize(
    ("pieces", "pause"),
    [
        (["Öffne YouTube."], brain_mod.COMMAND_PAUSE_S),
        (["Öffne YouTube", "und Twitch!"], brain_mod.COMMAND_PAUSE_S),
        (["Öffne YouTube..."], None),  # trailing off: he is not done
        (["Öffne YouTube"], None),  # no sentence end yet
        (["Notiz: Milch kaufen."], None),  # a dictation is open-ended
        (["Notiz: Was kaufen wir morgen?"], None),  # … even when it ends like a question (Codex)
        (["Erzähl mir was."], None),  # no reflex: the turn analyser decides
        (["Wie wird das Wetter?"], brain_mod.QUESTION_PAUSE_S),
    ],
)
def test_only_a_complete_command_or_question_skips_the_turn_fallback(
    monkeypatch: pytest.MonkeyPatch, pieces: list[str], pause: float | None
) -> None:
    from ace_desktop import reflex

    brain, _, _ = _brain(monkeypatch, turns=True)
    targets = reflex.Targets.from_config({"sites": {"youtube": "https://youtube.com", "twitch": "x"}})
    monkeypatch.setattr(brain, "_targets", lambda: targets)
    brain._pieces = list(pieces)  # noqa: SLF001
    assert brain._early_pause() == pause  # noqa: SLF001


def test_only_a_no_to_the_question_ends_the_turn_early(monkeypatch: pytest.MonkeyPatch) -> None:
    """24.11. (latency log): short answers to Ace's question waited 2.4 s. A NO may end the turn after
    0.6 s (refusing is safe); a YES never — „Freigabe erteilt … ist sie nicht“ (Codex r1)."""
    from ace_desktop import reflex

    brain, _, _ = _brain(monkeypatch, turns=True)
    monkeypatch.setattr(brain, "_targets", lambda: reflex.Targets.from_config({}))
    brain._pieces = ["Nein, lass das"]  # noqa: SLF001
    assert brain._early_pause() is None  # no question waits: Smart-Turn decides as before  # noqa: SLF001
    brain._question = brain_mod.Question("apr-1", "n", brain._clock())  # noqa: SLF001
    assert brain._early_pause() == brain_mod.COMMAND_PAUSE_S  # noqa: SLF001
    for yes in (["Freigabe erteilt"], ["Ja."], ["Freigabe erteilt."]):
        brain._pieces = yes  # noqa: SLF001
        assert brain._early_pause() is None, yes  # noqa: SLF001
    brain._pieces = ["Freigabe erteilt", "ist sie nicht."]  # noqa: SLF001 — the NO that followed counts
    assert brain._early_pause() == brain_mod.COMMAND_PAUSE_S  # noqa: SLF001


def test_an_unfinished_sentence_still_waits_for_the_end_of_the_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Ja.", said), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                TranscriptionFrame("Erzähl mir bitte", "noah", "2026-10-12T13:00:00Z"),
                TranscriptionFrame("Weißt du...?", "noah", "2026-10-12T13:00:01Z"),
                SleepFrame(brain_mod.QUESTION_PAUSE_S * 2),
            ],
        )
    )
    assert said == []  # no "?" of a finished question: the turn analyser (or its fallback) decides


def test_a_question_whose_text_arrives_after_noah_went_on_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex review 2026-10-12: the question's text can land while Noah already talks again."""
    from pipecat.frames.frames import VADUserStoppedSpeakingFrame

    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Ja.", said), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                VADUserStoppedSpeakingFrame(),
                VADUserStartedSpeakingFrame(),  # he goes on before Groq delivered the question
                TranscriptionFrame("Wie wird das Wetter?", "noah", "2026-10-12T13:00:00Z"),
                SleepFrame(brain_mod.QUESTION_PAUSE_S * 2),
            ],
        )
    )
    assert said == []


def test_a_further_piece_during_the_question_pause_re_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    from pipecat.frames.frames import VADUserStoppedSpeakingFrame

    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Ja.", said), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                VADUserStoppedSpeakingFrame(),
                TranscriptionFrame("Wie wird das Wetter?", "noah", "2026-10-12T13:00:00Z"),
                TranscriptionFrame("und dann", "noah", "2026-10-12T13:00:01Z"),  # not a finished question
                SleepFrame(brain_mod.QUESTION_PAUSE_S * 2),
            ],
        )
    )
    assert said == []


def test_noah_going_on_after_a_question_joins_both_sentences(monkeypatch: pytest.MonkeyPatch) -> None:
    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Ja.", said), turns=True)
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                TranscriptionFrame("Wie wird das Wetter?", "noah", "2026-10-12T13:00:00Z"),
                VADUserStartedSpeakingFrame(),  # he goes on within the short pause
                TranscriptionFrame("Morgen in Berlin.", "noah", "2026-10-12T13:00:02Z"),
                UserStoppedSpeakingFrame(),
                SleepFrame(brain_mod.LATE_PIECE_S * 2),
            ],
        )
    )
    assert said == ["Wie wird das Wetter? Morgen in Berlin."]


def test_a_sentence_arriving_after_ace_fell_asleep_is_not_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    brain, calls, _ = _brain(monkeypatch, llm=_llm_saying("Ja.", seen))
    brain._is_awake = lambda: False  # Whisper delivered it 5.9 s late, the gate already sleeps
    pushed = asyncio.run(_run_transcript(brain, "Bist du noch wach?"))
    assert seen == [] and calls == []
    assert not [f for f in pushed if isinstance(f, OutputTransportMessageUrgentFrame)]  # HUD stays "sleeping"


async def _run_transcript(brain: Any, text: str) -> list[Any]:
    pushed: list[Any] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    brain.push_frame = capture  # type: ignore[method-assign]
    await brain._on_transcript(text)
    if brain._task is not None:
        await brain._task
    return pushed


@pytest.mark.parametrize("action", ["wake", "sleep"])
def test_the_hud_button_always_gets_the_real_state_back(action: str) -> None:
    gate = WakeGate(FakeDetector(fire_on=0), start_awake=action == "wake")  # already in that state
    pushed: list[Any] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        pushed.append(frame)

    gate.push_frame = capture  # type: ignore[method-assign]
    asyncio.run(getattr(gate, action)("button"))
    assert pushed == []  # the voice itself does not repeat itself
    asyncio.run(getattr(gate, action)("button", confirm=True))
    expected = "awake" if action == "wake" else "sleeping"
    assert [f.message["state"] for f in pushed] == [expected]  # a stale HUD is corrected


def test_noah_going_on_before_ace_speaks_merges_the_sentences(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def llm(messages: list[dict[str, str]], private: bool = False, **_: Any) -> AsyncIterator[str]:
        seen.append(messages[-1]["content"])
        if len(seen) == 1:
            await asyncio.sleep(10)
        yield "Verstanden."

    brain, _, _ = _brain(monkeypatch, llm=llm, turns=True)
    interrupted: list[bool] = []

    async def capture(frame: Any, direction: Any = None) -> None:
        pass

    async def interrupt() -> None:
        interrupted.append(True)

    brain.push_frame = capture  # type: ignore[method-assign]
    brain.broadcast_interruption = interrupt  # type: ignore[method-assign]

    async def scenario() -> None:
        await brain._on_transcript("Ich wollte dir erklären")
        await asyncio.sleep(0.05)  # the answer is being prepared, nothing audible yet
        await brain._noah_goes_on()
        assert brain._pieces == ["Ich wollte dir erklären"] and interrupted == [True]
        brain._pieces.append("wie das Trading heute lief")
        await brain._flush_turn()
        assert brain._task is not None
        await brain._task

    asyncio.run(scenario())
    assert seen == ["Ich wollte dir erklären", "Ich wollte dir erklären wie das Trading heute lief"]
    users = [m["content"] for m in brain._history if m["role"] == "user"]
    assert users == ["Ich wollte dir erklären wie das Trading heute lief"]  # the half-thought left no trace


def test_once_ace_is_audible_going_on_is_a_normal_barge_in(monkeypatch: pytest.MonkeyPatch) -> None:
    brain, _, _ = _brain(monkeypatch, turns=True)
    brain._answering = ("Frage", 0)
    brain._bot_speaking = True
    asyncio.run(brain._noah_goes_on())
    assert brain._pieces == []  # not re-queued: what Ace already said stays said


def test_a_late_transcript_survives_a_real_pause_on_its_way(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex review 2026-09-24: the late flush ran AS the task it cancelled. That only worked while nothing
    on the way to the answer really waited — one real pause (HUD status) and Noah's sentence was lost."""
    said: list[str] = []
    brain, _, _ = _brain(monkeypatch, llm=_llm_saying("Ja.", said), turns=True)
    original = brain._status

    async def slow_status(message: dict) -> None:
        await asyncio.sleep(0.01)  # the HUD socket is busy for a moment
        await original(message)

    brain._status = slow_status
    asyncio.run(
        run_test(
            brain,
            frames_to_send=[
                VADUserStartedSpeakingFrame(),
                UserStoppedSpeakingFrame(),
                TranscriptionFrame("Wie wird das Wetter?", "noah", "2026-09-20T21:00:00Z"),
                SleepFrame(brain_mod.LATE_PIECE_S * 3),
            ],
        )
    )
    assert said == ["Wie wird das Wetter?"]


def test_after_a_barge_in_the_next_answer_knows_where_ace_was_cut_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Noah 6.12.: „hab nur gehustet, rede weiter“ → Ace picks up where he was cut off, not from the start."""
    notes: list[str | None] = []
    first = [
        "Rom wurde 753 vor Christus gegründet. ",
        "Die Stadt wuchs schnell. ",
        "Später kam das Kaiserreich.",
    ]

    async def llm(messages: list[dict[str, str]], private: bool = False, **kw: Any) -> AsyncIterator[str]:
        notes.append(kw.get("note"))
        for piece in first if len(notes) == 1 else ["Kein Problem."]:
            yield piece

    brain, _, _ = _brain(monkeypatch, llm=llm)
    now = [100.0]
    brain._clock = lambda: now[0]  # type: ignore[method-assign]

    async def capture(frame: Any, direction: Any = None) -> None:
        pass

    brain.push_frame = capture  # type: ignore[method-assign]
    asyncio.run(brain._answer("Erzähl mir was über Rom."))

    async def frames() -> None:
        await brain.process_frame(BotStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        now[0] += 3.0  # 3 s audible ≈ 42 characters: inside sentence 2
        await brain.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)

    asyncio.run(frames())
    now[0] += 5.0
    asyncio.run(brain._answer("Alles gut, ich hab nur gehustet, rede weiter."))
    assert notes[0] is None
    assert notes[1] is not None and "Satz 2 von 3" in notes[1] and "„…Die" in notes[1]
    assert "vor 5 s" in notes[1]
    # an answer heard to the end, or a cut long ago, adds nothing
    assert brain_mod.Cut(0.0, 99.0, first, True).note(1.0) is None
    assert brain_mod.Cut(0.0, 1.0, first, True).note(brain_mod.CUT_KEEP_S + 1) is None
    # words that stayed in the subscription are never quoted, only the place
    hidden = brain_mod.Cut(0.0, 3.0, first, False).note(1.0)
    assert (
        hidden is not None
        and "Satz 2 von 3" in hidden
        and "„" not in hidden.split("deiner letzten Antwort")[1][:3]
    )


def test_a_barge_in_while_the_answer_is_still_streaming_is_remembered_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex r1: the cut also counts when Noah talks over Ace before the brain has finished its answer."""
    notes: list[str | None] = []
    hang = asyncio.Event()

    async def llm(messages: list[dict[str, str]], private: bool = False, **kw: Any) -> AsyncIterator[str]:
        notes.append(kw.get("note"))
        if len(notes) == 1:
            yield "Rom wurde 753 vor Christus gegründet. "
            yield "Die Stadt wuchs schnell. "
            await hang.wait()  # still thinking about sentence three
        yield "Kein Problem."

    brain, _, _ = _brain(monkeypatch, llm=llm)
    now = [100.0]
    brain._clock = lambda: now[0]  # type: ignore[method-assign]

    async def capture(frame: Any, direction: Any = None) -> None:
        pass

    brain.push_frame = capture  # type: ignore[method-assign]

    async def scenario() -> None:
        brain._task = asyncio.create_task(brain._answer("Erzähl mir was über Rom."))
        for _ in range(20):
            await asyncio.sleep(0)
        await brain.process_frame(BotStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        now[0] += 1.0  # 14 characters: inside sentence 1
        await brain.process_frame(VADUserStartedSpeakingFrame(), FrameDirection.DOWNSTREAM)
        assert brain._task is None
        await brain._answer("rede weiter")

    asyncio.run(scenario())
    assert (
        notes[1] is not None and "Satz 1 von 1" in notes[1] and "„…Rom wurde" in notes[1]
    )  # sentence 2 never reached the voice
