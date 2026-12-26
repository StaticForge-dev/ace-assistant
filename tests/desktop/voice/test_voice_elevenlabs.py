"""ElevenLabs as Ace's first voice, Edge and Piper behind it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from ace_desktop.voice.tts import (
    ELEVEN_RATE,
    AceTTSService,
    Breaker,
    OnlineVoice,
    VoiceRefused,
)
from pipecat.frames.frames import TTSAudioRawFrame, TTSSpeakFrame
from pipecat.tests.utils import run_test


class FakePiper:
    class config:  # noqa: N801 — mirrors piper.PiperVoice.config
        sample_rate = 16_000

    def synthesize(self, text: str) -> list[Any]:
        return [type("Chunk", (), {"audio_int16_bytes": b"\x05\x00" * 1600})]


def _service(eleven, edge=None, private: bool = False) -> AceTTSService:  # noqa: ANN001
    async def edge_ok(text: str, voice: str) -> AsyncIterator[bytes]:
        yield b"\x02\x00" * 2400

    premium = OnlineVoice("elevenlabs", eleven, ELEVEN_RATE, 1.0, Breaker(failures=2, cooldown_s=600))
    return AceTTSService(
        piper_model=Path("unused"),
        edge=edge or edge_ok,
        premium=premium,
        piper_voice=FakePiper(),
        private_mode=lambda: private,
    )


def _speak(service: AceTTSService, text: str = "Guten Abend.") -> bytes:
    down, _ = asyncio.run(run_test(service, frames_to_send=[TTSSpeakFrame(text)]))
    return b"".join(f.audio for f in down if isinstance(f, TTSAudioRawFrame))


def test_elevenlabs_speaks_first_when_configured() -> None:
    async def eleven(text: str) -> AsyncIterator[bytes]:
        yield b"\x07\x00" * 2400

    service = _service(eleven)
    assert [v.name for v in service.voices] == ["elevenlabs", "edge"]
    assert b"\x07\x00" in _speak(service)
    assert service.last_engine == "elevenlabs"


def test_empty_quota_switches_to_edge_at_once_and_stays_there() -> None:
    calls: list[str] = []

    async def refused(text: str) -> AsyncIterator[bytes]:
        calls.append(text)
        raise VoiceRefused("ElevenLabs 401: quota_exceeded")
        yield b""  # pragma: no cover

    service = _service(refused)
    assert b"\x02\x00" in _speak(service)  # Edge spoke — Ace never went silent
    assert service.last_engine == "edge"
    assert service.voices[0].breaker.open  # tripped on the first refusal, no retry per sentence
    # the next sentence does not even ask ElevenLabs (a pipecat service runs one test pipeline only)
    assert asyncio.run(service._online_source(service.voices[0], "Noch ein Satz.")) is None
    assert calls == ["Guten Abend."]


def test_a_network_hiccup_counts_but_does_not_give_up_at_once() -> None:
    async def flaky(text: str) -> AsyncIterator[bytes]:
        raise ConnectionError("reset")
        yield b""  # pragma: no cover

    service = _service(flaky)
    _speak(service)
    assert service.last_engine == "edge"
    assert not service.voices[0].breaker.open  # one failure is not yet a pattern


def test_private_mode_never_uses_elevenlabs() -> None:
    calls: list[str] = []

    async def eleven(text: str) -> AsyncIterator[bytes]:
        calls.append(text)
        yield b"\x07\x00" * 2400

    service = _service(eleven, private=True)
    assert b"\x05\x00" in _speak(service)  # Piper only
    assert calls == [] and service.last_engine == "piper"


def test_without_a_key_the_chain_is_edge_then_piper() -> None:
    service = AceTTSService(piper_model=Path("unused"), piper_voice=FakePiper())
    assert [v.name for v in service.voices] == ["edge"]


# --- wiring: key + providers.yaml, fail-closed --------------------------------------------------


class Router:
    def __init__(self, allowed: bool) -> None:
        self.ok = allowed

    def allowed(self, provider: str, data_class: str) -> bool:
        return self.ok and provider == "elevenlabs_tts"


def test_no_key_means_no_elevenlabs() -> None:
    from ace_desktop.voice.tts import premium_voice

    assert premium_voice(lambda name: None, Router(True)) is None


def test_a_key_is_not_enough_when_providers_yaml_does_not_allow_it() -> None:
    from ace_desktop.voice.tts import premium_voice

    keys = {"ELEVENLABS_API_KEY": "k"}
    assert premium_voice(keys.get, Router(False)) is None
    voice = premium_voice(keys.get, Router(True))
    assert voice is not None and voice.name == "elevenlabs" and voice.rate == ELEVEN_RATE


def test_the_real_config_allows_elevenlabs_for_personal_and_sensitive_speech() -> None:
    """Noah 27.11. „ElevenLabs freigeben“: his own voice also speaks the trading/mail/shop answers
    (Codex 15.08); Edge stays without ``sensitive``."""
    from ace_kernel.config import load_models, load_providers
    from ace_kernel.router import Router as RealRouter

    config = Path(__file__).resolve().parents[3] / "config"
    router = RealRouter(
        load_providers(config / "providers.yaml"), load_models(config / "models.yaml"), host="desktop"
    )
    assert router.allowed("elevenlabs_tts", "personal")
    assert router.allowed("elevenlabs_tts", "sensitive")
    assert not router.allowed("edge_tts", "sensitive")


class _Content:
    def __init__(self, chunks: list[bytes], fail_after: int | None) -> None:
        self._chunks, self._fail_after = chunks, fail_after

    async def iter_chunked(self, _size: int) -> AsyncIterator[bytes]:
        import aiohttp

        for i, chunk in enumerate(self._chunks):
            if self._fail_after is not None and i == self._fail_after:
                raise aiohttp.ServerDisconnectedError()
            yield chunk


class _Response:
    def __init__(self, content: _Content) -> None:
        self.status, self.content = 200, content

    def raise_for_status(self) -> None:
        pass

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        pass


class _Session:
    """Fake kept-alive session: each post() takes the next scripted outcome."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes, self.urls, self.closed = outcomes, [], False

    def post(self, url: str, **_kw: Any) -> _Response:
        self.urls.append(url)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return _Response(outcome)

    async def close(self) -> None:
        self.closed = True


def _collect(session: _Session, monkeypatch: Any, **kw: Any) -> list[bytes]:
    from ace_desktop.voice import tts

    monkeypatch.setattr(tts, "_eleven_session", lambda: session)

    async def go() -> list[bytes]:
        return [c async for c in tts.elevenlabs_stream("Gerne.", api_key="k", **kw)]

    return asyncio.run(go())


def test_elevenlabs_favours_clarity_by_default_and_latency_stays_selectable(monkeypatch: Any) -> None:
    session = _Session([_Content([b"\x01\x02"], None)])
    assert _collect(session, monkeypatch, model="eleven_multilingual_v2") == [b"\x01\x02"]
    assert "optimize_streaming_latency=1" in session.urls[0]
    session = _Session([_Content([b"\x01\x02"], None)])
    _collect(session, monkeypatch)
    assert "optimize_streaming_latency" not in session.urls[0]
    session = _Session([_Content([b"\x01\x02"], None)])
    _collect(session, monkeypatch, latency=0)
    assert "optimize_streaming_latency" not in session.urls[0]


def test_amounts_are_spoken_as_words() -> None:
    from ace_desktop.voice.tts import number_words, speakable

    assert number_words(58_500) == "achtundfünfzigtausendfünfhundert"
    assert number_words(101_000) == "hunderteintausend"
    assert number_words(21_000) == "einundzwanzigtausend"
    assert number_words(1_200_000) == "eine Million zweihunderttausend"
    said = speakable("Bitcoin liegt bei 58.500 €, rund $64.135, minus 0,84 % — 107.662 Euro Hoch.")
    assert said == (
        "Bitcoin liegt bei achtundfünfzigtausend fünfhundert Euro, rund vierundsechzigtausend hundert "
        "fünfunddreißig Dollar, minus null Komma acht vier Prozent — hundertsiebentausend sechshundert "
        "zweiundsechzig Euro Hoch."
    )
    assert speakable("rund 67.558 Dollar, 393 Dollar") == (
        "rund siebenundsechzigtausend fünfhundert achtundfünfzig Dollar, dreihundert dreiundneunzig Dollar"
    )
    assert speakable("1.200.000 €") == "eine Million zweihunderttausend Euro"
    assert speakable("Von 16 Trades sind 3 gewonnen und 11 verloren, 0 offen, 1 Trade") == (
        "Von sechzehn Trades sind drei gewonnen und elf verloren, null offen, 1 Trade"
    )
    assert speakable("Telefon +49 30 12 34 56") == "Telefon +49 30 12 34 56"
    assert speakable("PIN 12 34, Code 4711") == "PIN 12 34, Code 4711"
    assert speakable("PIN 12  34, Tel\t030\t12 34") == "PIN 12  34, Tel\t030\t12 34"
    assert speakable("Mein 16. Geburtstag, 2. Platz") == "Mein 16. Geburtstag, 2. Platz"
    assert speakable("Er belegte den 2.") == "Er belegte den 2."
    assert speakable("PIN" + " " * 30 + "5678") == "PIN" + " " * 30 + "5678"
    assert speakable("PIN 2026, PIN\n5678, 12 34") == "PIN 2026, PIN\n5678, 12 34"  # Codex r5
    assert speakable("PIN 12" + " " * 20 + "34") == "PIN 12" + " " * 20 + "34"
    assert speakable("Um 12:30 Uhr und 08:05 Uhr") == "Um zwölf Uhr dreißig und acht Uhr fünf"
    assert speakable("Es sind 16.") == "Es sind sechzehn."
    assert speakable("der 16. Versuch, am 3. Mai, Samstag, 3. Oktober") == (
        "der 16. Versuch, am 3. Mai, Samstag, 3. Oktober"
    )
    assert speakable("Windows 11, Top 3, M6b, 3–5 Tage") == "Windows elf, Top drei, M6b, drei–fünf Tage"
    # versions stay digits
    assert speakable("Version 2.1.312, 12 Tage") == "Version 2.1.312, zwölf Tage"
    assert speakable("-0,5 % in 3-5 Tagen") == "minus null Komma fünf Prozent in 3-5 Tagen"
    # ambiguous or code-like numbers are never guessed at (Codex): US thousands, leading zeros
    assert speakable("$1,234") == "1,234 Dollar"
    assert speakable("PIN 001234") == "PIN 001234"
    assert speakable("der 100. Versuch") == "der 100. Versuch"  # maybe an ordinal: digits
    assert speakable("Stand 18.11.2026") == "Stand 18. November zweitausendsechsundzwanzig"


def test_a_dropped_kept_alive_connection_is_retried_once_before_any_audio(monkeypatch: Any) -> None:
    import aiohttp

    session = _Session([aiohttp.ServerDisconnectedError(), _Content([b"\x01\x02"], None)])
    assert _collect(session, monkeypatch) == [b"\x01\x02"]
    assert len(session.urls) == 2
    assert not session.closed


def test_a_connection_lost_mid_sentence_is_never_spoken_twice(monkeypatch: Any) -> None:
    import aiohttp
    import pytest

    session = _Session([_Content([b"\x01\x02", b"\x03\x04"], 1), _Content([b"\x09\x09"], None)])
    with pytest.raises(aiohttp.ServerDisconnectedError):
        _collect(session, monkeypatch)
    assert len(session.urls) == 1


def test_elevenlabs_latency_setting_is_clamped_to_safe_levels() -> None:
    from ace_desktop.voice.tts import ELEVEN_LATENCY, eleven_latency

    assert [eleven_latency(v) for v in ("0", "1", " 3 ")] == [0, 1, 3]
    assert eleven_latency("4") == ELEVEN_LATENCY  # 4 would switch off ElevenLabs' number normaliser
    assert eleven_latency(None) == eleven_latency("schnell") == ELEVEN_LATENCY


class _BodySession(_Session):
    def __init__(self, outcomes: list[Any]) -> None:
        super().__init__(outcomes)
        self.bodies: list[dict[str, Any]] = []

    def post(self, url: str, **kw: Any) -> _Response:
        self.bodies.append(kw.get("json") or {})
        return super().post(url, **kw)


def test_elevenlabs_gets_what_was_said_before_as_context(monkeypatch: Any) -> None:
    from ace_desktop.voice import tts

    session = _BodySession([_Content([b"\x01\x02"], None), _Content([b"\x01\x02"], None)])
    _collect(session, monkeypatch)
    assert "previous_text" not in session.bodies[0]  # the first sentence of an answer: nothing before
    _collect(
        session, monkeypatch, model="eleven_multilingual_v2", previous="x" * 1000 + " Das war der erste Satz."
    )
    said = session.bodies[1]["previous_text"]
    assert said.endswith("Das war der erste Satz.") and len(said) == tts.PREVIOUS_CHARS
    assert session.bodies[1]["text"] == "Gerne."  # only the new words are spoken (and billed)


def test_v3_never_gets_previous_text(monkeypatch: Any) -> None:
    session = _BodySession([_Content([b"\x01\x02"], None)])
    _collect(session, monkeypatch, model="eleven_v3_conversational", previous="Der erste Satz.")
    assert "previous_text" not in session.bodies[0]


def test_the_sentences_of_one_answer_flow_on_and_a_new_answer_starts_fresh() -> None:
    from pipecat.frames.frames import LLMFullResponseEndFrame, LLMFullResponseStartFrame, LLMTextFrame

    plain_calls: list[str] = []
    continued_calls: list[tuple[str, str]] = []

    async def eleven(text: str) -> AsyncIterator[bytes]:
        plain_calls.append(text)
        yield b"\x07\x00" * 2400

    async def eleven_on(text: str, previous: str) -> AsyncIterator[bytes]:
        continued_calls.append((text, previous))
        yield b"\x07\x00" * 2400

    premium = OnlineVoice(
        "elevenlabs", eleven, ELEVEN_RATE, 1.0, Breaker(failures=2, cooldown_s=600), eleven_on
    )

    async def edge_ok(text: str, voice: str) -> AsyncIterator[bytes]:
        yield b"\x02\x00" * 2400

    service = AceTTSService(
        piper_model=Path("unused"), edge=edge_ok, premium=premium, piper_voice=FakePiper()
    )
    rest = "Der Code ist E15. Ob er gilt, siehst du im Warenkorb."

    def answer(first: str) -> list[Any]:
        return [
            LLMFullResponseStartFrame(),
            LLMTextFrame(first),
            LLMTextFrame(rest),
            LLMFullResponseEndFrame(),
        ]

    asyncio.run(run_test(service, frames_to_send=[*answer("Klar, mach ich."), *answer("Gute Frage.")]))
    assert plain_calls == ["Klar, mach ich.", "Gute Frage."]  # each answer starts afresh
    assert continued_calls == [(rest, "Klar, mach ich."), (rest, "Gute Frage.")]


def test_codex_15_08_business_data_is_spoken_by_elevenlabs_or_piper_never_by_edge() -> None:
    """Noah 27.11.: ElevenLabs may speak trading/mail/shop answers; Edge may not (providers.yaml) — when
    ElevenLabs is down a sensitive answer falls through to Piper on the PC, a plain one to Edge as before."""
    edge_calls: list[str] = []

    async def edge(text: str, voice: str) -> AsyncIterator[bytes]:
        edge_calls.append(text)
        yield b"\x02\x00" * 2400

    async def eleven(text: str) -> AsyncIterator[bytes]:
        yield b"\x07\x00" * 2400

    async def down(text: str) -> AsyncIterator[bytes]:
        raise VoiceRefused("ElevenLabs 401: quota_exceeded")
        yield b""  # pragma: no cover

    def may_hear(provider: str, data_class: str) -> bool:
        return (provider, data_class) in {("elevenlabs_tts", "sensitive"), ("edge_tts", "personal")}

    def service(premium: Any, secret: Any) -> AceTTSService:
        return AceTTSService(
            piper_model=Path("unused"), edge=edge, piper_voice=FakePiper(), sensitive=secret,
            may_hear=may_hear,
            premium=OnlineVoice("elevenlabs", premium, ELEVEN_RATE, 1.0, Breaker(failures=2, cooldown_s=600),
                                provider="elevenlabs_tts"),
        )  # fmt: skip

    ok = service(eleven, lambda: True)
    assert b"\x07\x00" in _speak(ok) and ok.last_engine == "elevenlabs"
    gone = service(down, lambda: True)
    assert b"\x05\x00" in _speak(gone) and gone.last_engine == "piper" and edge_calls == []
    plain = service(down, lambda: False)
    assert b"\x02\x00" in _speak(plain) and plain.last_engine == "edge"  # not business data: Edge as before

    def broken() -> bool:
        raise RuntimeError("state")

    unsure = service(down, broken)
    edge_calls.clear()
    assert b"\x05\x00" in _speak(unsure) and edge_calls == []  # unknown = sensitive
    vague = service(down, lambda: None)
    assert b"\x05\x00" in _speak(vague) and edge_calls == []  # only a clear „no“ is plain speech
    no_router = AceTTSService(piper_model=Path("unused"), edge=edge, piper_voice=FakePiper(),
                              sensitive=lambda: True)  # fmt: skip
    assert b"\x05\x00" in _speak(no_router) and edge_calls == []  # no router: nothing online for it


def test_codex_15_08_r4_a_business_sentence_spoken_after_the_mark_ran_out_never_reaches_edge() -> None:
    """The sentence waited in the voice's queue longer than the mark holds: the voice still knows it as
    business data, because the brain handed over the text itself; a plain sentence goes to Edge as before."""
    from ace_desktop.voice.brain import VoiceState

    edge_calls: list[str] = []

    async def edge(text: str, voice: str) -> AsyncIterator[bytes]:
        edge_calls.append(text)
        yield b"\x02\x00" * 2400

    async def down(text: str) -> AsyncIterator[bytes]:
        raise VoiceRefused("ElevenLabs 401: quota_exceeded")
        yield b""  # pragma: no cover

    state = VoiceState()
    state.mark_sensitive()
    state.keep_sensitive("Claudes Arena: **Long BTC**, 68.345 Dollar.")  # handed to the voice
    state.keep_sensitive("Kontostand: __68.345 Dollar__.")  # underscore Markdown too (Codex r5)
    state.sensitive_until = 0.0  # … and the mark runs out before the voice gets to it

    def service() -> AceTTSService:
        return AceTTSService(
            piper_model=Path("unused"), edge=edge, piper_voice=FakePiper(),
            sensitive=state.speaking_sensitive,
            may_hear=lambda provider, data_class: data_class != "sensitive",
            premium=OnlineVoice("elevenlabs", down, ELEVEN_RATE, 1.0, Breaker(failures=2, cooldown_s=600),
                                provider="elevenlabs_tts"),
        )  # fmt: skip

    assert b"\x05\x00" in _speak(service(), "Claudes Arena: Long BTC, 68.345 Dollar.") and edge_calls == []
    assert b"\x05\x00" in _speak(service(), "Kontostand: 68.345 Dollar.") and edge_calls == []
    assert b"\x02\x00" in _speak(service(), "Wie spät ist es?") and edge_calls == ["Wie spät ist es?"]
