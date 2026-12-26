"""Gemini as voice brain: only his own sentences, never sensitive, never in Privat-Modus."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from ace_desktop.voice import brain as brain_mod
from ace_desktop.voice.brain import ProviderRefused, ProviderUnavailable, VoiceLLM
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import Router
from aiohttp import web
from aiohttp.test_utils import TestServer
from api_on_config import api_on_config

CONFIG = api_on_config()


def _router() -> Router:
    return Router(
        load_providers(CONFIG / "providers.yaml"), load_models(CONFIG / "models.yaml"), host="desktop"
    )


def _only_gemini(name: str) -> str | None:
    return "g-secret" if name == "GEMINI_API_KEY" else None


class FakeClaude:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def ask(self, text: str) -> AsyncIterator[str]:
        self.asked.append(text)
        yield "Von Claude."


async def _collect(stream: AsyncIterator[str]) -> str:
    return "".join([piece async for piece in stream])


def _fake_sse(calls: list[dict[str, Any]], events: list[dict[str, Any]]):  # noqa: ANN202
    async def sse(provider: str, url: str, payload: dict, headers: dict) -> AsyncIterator[dict]:
        calls.append({"provider": provider, "url": url, "payload": payload, "headers": headers})
        for event in events:
            yield event

    return sse


def _event(text: str, thought: bool = False) -> dict[str, Any]:
    part: dict[str, Any] = {"text": text}
    if thought:
        part["thought"] = True
    return {"candidates": [{"content": {"parts": [part]}}]}


def test_noahs_sentences_go_to_gemini_with_the_key_in_the_header(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    events = [_event("plan", thought=True), _event("Guten "), _event("Abend.")]
    monkeypatch.setattr(brain_mod, "_sse", _fake_sse(calls, events))
    claude = FakeClaude()
    llm = VoiceLLM(_router(), key=_only_gemini, soul="Persona", claude=claude)
    messages = [
        {"role": "user", "content": "Hallo"},
        {"role": "assistant", "content": "Sir?"},
        {"role": "user", "content": "Wie geht's?"},
    ]

    assert asyncio.run(_collect(llm.stream(messages))) == "Guten Abend."  # thought parts are not spoken
    assert claude.asked == []
    (call,) = calls
    assert call["provider"] == "gemini_free"
    assert "gemini-2.5-flash:streamGenerateContent" in call["url"]
    assert "g-secret" not in call["url"]  # URLs end up in logs
    assert call["headers"]["x-goog-api-key"] == "g-secret"
    payload = call["payload"]
    system = payload["systemInstruction"]["parts"][0]["text"]
    assert system.startswith("Persona\n\nJetzt: ")
    assert [c["role"] for c in payload["contents"]] == ["user", "model", "user"]
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}


def test_private_mode_never_reaches_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(brain_mod, "_sse", _fake_sse(calls, [_event("nie")]))
    claude = FakeClaude()
    llm = VoiceLLM(_router(), key=_only_gemini, soul="p", claude=claude)

    text = asyncio.run(_collect(llm.stream([{"role": "user", "content": "geheim"}], True)))

    assert text == "Von Claude."
    assert calls == []


def test_sensitive_without_claude_has_no_provider_at_all() -> None:
    from ace_kernel.router import NoProviderError

    with pytest.raises(NoProviderError):
        _router().route("voice_brain", "sensitive", available=lambda p: p == "gemini_free")


def test_gemini_overloaded_falls_back_to_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    async def busy(provider: str, url: str, payload: dict, headers: dict) -> AsyncIterator[dict]:
        raise ProviderUnavailable("gemini_free antwortet 503")
        yield {}  # pragma: no cover

    monkeypatch.setattr(brain_mod, "_sse", busy)
    claude = FakeClaude()
    llm = VoiceLLM(_router(), key=_only_gemini, soul="p", claude=claude)
    messages = [{"role": "user", "content": "Hallo"}]

    assert asyncio.run(_collect(llm.stream(messages))) == "Von Claude."
    assert "gemini_free" not in llm.refused  # only down for this answer, tried again next time


async def _serve(status: int, body: str, sse: list[str] | None = None) -> list[dict[str, Any]]:
    async def handler(request: web.Request) -> web.StreamResponse:
        if status != 200:
            return web.Response(status=status, text=body)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for line in sse or []:
            await response.write(f"{line}\r\n\r\n".encode())
        return response

    app = web.Application()
    app.router.add_post("/x", handler)
    server = TestServer(app)
    await server.start_server()
    try:
        chunks = []
        async for event in brain_mod._sse("gemini_free", str(server.make_url("/x")), {}, {}):
            chunks.append(event)
        return chunks
    finally:
        await server.close()


def test_invalid_gemini_key_counts_as_refused() -> None:
    body = (
        '{"error": {"code": 400, "status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}}'
    )
    with pytest.raises(ProviderRefused):
        asyncio.run(_serve(400, body))


@pytest.mark.parametrize("status", [429, 503])
def test_busy_gemini_counts_as_unavailable(status: int) -> None:
    with pytest.raises(ProviderUnavailable):
        asyncio.run(_serve(status, "busy"))


def test_sse_events_are_parsed() -> None:
    events = asyncio.run(_serve(200, "", ['data: {"a": 1}', ": keep-alive", 'data: {"b": 2}']))
    assert events == [{"a": 1}, {"b": 2}]


def test_daily_quota_skips_gemini_until_the_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    calls: list[str] = []

    async def exhausted(provider: str, url: str, payload: dict, headers: dict) -> AsyncIterator[dict]:
        calls.append(provider)
        raise brain_mod.ProviderExhausted("gemini_free antwortet 429 (Tageslimit)")
        yield {}  # pragma: no cover

    monkeypatch.setattr(brain_mod, "_sse", exhausted)
    clock = {"now": datetime(2026, 9, 21, 20, 0, tzinfo=UTC)}
    llm = VoiceLLM(_router(), key=_only_gemini, soul="p", claude=FakeClaude(), now=lambda: clock["now"])
    messages = [{"role": "user", "content": "Hallo"}]

    assert asyncio.run(_collect(llm.stream(messages))) == "Von Claude."
    assert asyncio.run(_collect(llm.stream(messages))) == "Von Claude."
    assert calls == ["gemini_free"]  # not asked again the same day — no wasted round trip per sentence
    clock["now"] = datetime(2026, 9, 22, 8, 1, tzinfo=UTC)  # after midnight Pacific
    asyncio.run(_collect(llm.stream(messages)))
    assert calls == ["gemini_free", "gemini_free"]


def test_quota_reset_is_midnight_pacific() -> None:
    from datetime import UTC, datetime

    assert brain_mod.next_quota_reset(datetime(2026, 9, 21, 20, 0, tzinfo=UTC)) == datetime(
        2026, 9, 22, 8, 0, tzinfo=UTC
    )
    assert brain_mod.next_quota_reset(datetime(2026, 9, 21, 5, 0, tzinfo=UTC)) == datetime(
        2026, 9, 21, 8, 0, tzinfo=UTC
    )


def test_a_hanging_free_brain_hands_over_after_the_first_word_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def hangs(provider: str, url: str, payload: dict, headers: dict) -> AsyncIterator[dict]:
        await asyncio.sleep(60)
        yield {}  # pragma: no cover

    monkeypatch.setattr(brain_mod, "_sse", hangs)
    monkeypatch.setattr(brain_mod, "FIRST_WORD_S", 0.05)
    llm = VoiceLLM(_router(), key=_only_gemini, soul="p", claude=FakeClaude())

    assert asyncio.run(_collect(llm.stream([{"role": "user", "content": "Hallo"}]))) == "Von Claude."
    assert "gemini_free" not in llm.exhausted and "gemini_free" not in llm.refused


def test_a_daily_quota_429_is_recognised() -> None:
    quota = "GenerateRequestsPerDayPerProjectPerModel-FreeTier"
    body = f'{{"error": {{"code": 429, "details": [{{"violations": [{{"quotaId": "{quota}"}}]}}]}}}}'
    with pytest.raises(brain_mod.ProviderExhausted):
        asyncio.run(_serve(429, body))


def test_the_brain_knows_the_date_and_time_in_noahs_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without it the brain guessed "was ist morgen?" from its training data (PROGRESS: Kleinigkeiten)."""
    from datetime import UTC, datetime

    from ace_desktop.voice.brain import now_line

    assert now_line(datetime(2026, 9, 27, 12, 5, tzinfo=UTC)) == (
        "Jetzt: Sonntag, 27. September 2026, 14:05 Uhr (Noahs Zeit)."  # summer time: UTC+2
    )
    assert now_line(datetime(2026, 12, 31, 23, 30, tzinfo=UTC)).startswith(
        "Jetzt: Freitag, 1. Januar 2027, 00:30"
    )
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(brain_mod, "_sse", _fake_sse(calls, [_event("Sonntag.")]))
    fixed = datetime(2026, 9, 27, 12, 5, tzinfo=UTC)
    llm = VoiceLLM(_router(), key=_only_gemini, soul="Persona", now=lambda: fixed)
    asyncio.run(_collect(llm.stream([{"role": "user", "content": "Welcher Tag ist heute?"}])))
    assert (
        "Sonntag, 27. September 2026, 14:05" in calls[0]["payload"]["systemInstruction"]["parts"][0]["text"]
    )


def test_a_naive_time_counts_as_utc_not_as_the_host_zone() -> None:
    from datetime import datetime

    from ace_desktop.voice.brain import now_line

    assert "14:05" in now_line(datetime(2026, 9, 27, 12, 5))  # noqa: DTZ001 — exactly the case under test
