"""Claude CLI voice brain: one long-lived stream-json session, and the provider fallback chain."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.voice.brain import ProviderRefused, VoiceLLM
from ace_desktop.voice.claude_brain import ClaudeSession
from ace_kernel.config import load_models, load_providers
from ace_kernel.router import NoProviderError, Router
from api_on_config import api_on_config

CONFIG = api_on_config()

# A stand-in for `claude -p --input-format stream-json --output-format stream-json`: every user line is
# answered with two text deltas and a result; "fehler" answers with an error result.
FAKE_CLI = r"""
import json, sys
turn = 0
for line in sys.stdin:
    msg = json.loads(line)["message"]["content"]
    turn += 1
    def out(obj):
        sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()
    out({"type": "system", "subtype": "init"})
    if msg == "fehler":
        out({"type": "result", "is_error": True, "result": "usage limit"})
        continue
    for piece in (f"Antwort {turn} ", f"auf {msg}"):
        delta = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": piece}}
        out({"type": "stream_event", "event": delta})
    out({"type": "result", "is_error": False, "result": "ok"})
"""


@pytest.fixture
def session(tmp_path: Path) -> ClaudeSession:
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLI, "utf-8")
    return ClaudeSession("persona", cwd=tmp_path, argv=[sys.executable, str(script)])


async def _collect(stream: AsyncIterator[str]) -> str:
    return "".join([piece async for piece in stream])


def test_one_process_answers_several_turns(session: ClaudeSession) -> None:
    async def scenario() -> tuple[str, str, int | None]:
        first = await _collect(session.ask("A"))
        pid = session._proc.pid if session._proc else None
        second = await _collect(session.ask("B"))
        assert session._proc is not None and session._proc.pid == pid  # no restart per question
        await session.close()
        return first, second, pid

    first, second, _ = asyncio.run(scenario())
    assert (first, second) == ("Antwort 1 auf A", "Antwort 2 auf B")


def test_abandoned_turn_restarts_the_process_instead_of_waiting(session: ClaudeSession) -> None:
    """Codex M3 #1: reading a long abandoned answer away could delay the next question by many seconds."""

    async def scenario() -> tuple[str, bool]:
        stream = session.ask("A")
        assert await anext(stream) == "Antwort 1 "
        old = session._proc
        await stream.aclose()
        answer = await _collect(session.ask("B"))
        fresh = session._proc is not old
        await session.close()
        return answer, fresh

    answer, fresh = asyncio.run(scenario())
    assert fresh and answer == "Antwort 1 auf B"  # a new process answered at once


def test_cancelled_consumer_also_restarts(session: ClaudeSession) -> None:
    async def scenario() -> str:
        async def consume() -> None:
            async for _ in session.ask("A"):
                await asyncio.sleep(10)  # barge-in cancels the task while it holds the answer

        task = asyncio.create_task(consume())
        await asyncio.sleep(1.0)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        answer = await asyncio.wait_for(_collect(session.ask("B")), 10)
        await session.close()
        return answer

    assert asyncio.run(scenario()) == "Antwort 1 auf B"


def test_error_result_is_raised(session: ClaudeSession) -> None:
    async def scenario() -> None:
        try:
            with pytest.raises(RuntimeError, match="usage limit"):
                await _collect(session.ask("fehler"))
        finally:
            await session.close()

    asyncio.run(scenario())


class FakeClaude:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def ask(self, text: str) -> AsyncIterator[str]:
        self.asked.append(text)
        yield "Von Claude."


def _router() -> Router:
    return Router(
        load_providers(CONFIG / "providers.yaml"), load_models(CONFIG / "models.yaml"), host="desktop"
    )


def test_refused_free_tier_falls_through_to_claude(monkeypatch: pytest.MonkeyPatch) -> None:
    claude = FakeClaude()
    llm = VoiceLLM(
        _router(), key=lambda name: "x" if name == "CEREBRAS_API_KEY" else None, soul="p", claude=claude
    )
    http_calls: list[str] = []

    async def refused(self: Any, route: Any, messages: Any, *_: Any) -> AsyncIterator[str]:
        http_calls.append(route.provider)
        raise ProviderRefused("402 payment required")
        yield ""  # pragma: no cover

    monkeypatch.setattr(VoiceLLM, "_http", refused)
    messages = [{"role": "user", "content": "Wie geht's?"}]
    assert asyncio.run(_collect(llm.stream(messages))) == "Von Claude."
    assert asyncio.run(_collect(llm.stream(messages))) == "Von Claude."
    assert http_calls == ["cerebras"]  # refused once, then skipped for the session
    # the CLI session got its persona once at start: each question carries the current time in front
    assert [text.splitlines()[-1] for text in claude.asked] == ["Wie geht's?", "Wie geht's?"]
    assert all(text.startswith("<zeit>Jetzt: ") for text in claude.asked)  # clearly delimited (Codex)


def test_no_brain_at_all_is_an_error() -> None:
    llm = VoiceLLM(_router(), key=lambda name: None, soul="p", claude=None)
    with pytest.raises(NoProviderError):
        asyncio.run(_collect(llm.stream([{"role": "user", "content": "Hallo"}])))


class ActingClaude(FakeClaude):
    def __init__(self, answer: str) -> None:
        super().__init__()
        self.answer = answer

    async def ask(self, text: str) -> AsyncIterator[str]:
        self.asked.append(text)
        yield self.answer


TELEGRAM_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "telegram_send",
            "description": "Schickt Noah eine Nachricht in seinen Telegram-Chat.",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
        },
    }
]


def _calls(llm: VoiceLLM, messages: list[dict[str, Any]]) -> list[Any]:
    async def run() -> list[Any]:
        return [piece async for piece in llm.stream(messages, tools=TELEGRAM_TOOL)]

    return asyncio.run(run())


def test_the_subscription_fallback_gets_the_tools_too() -> None:
    """Live check 2026-10-14: Groq slow, Gemini/Cerebras without credit → Claude said „kann ich nicht“."""
    from ace_desktop.voice.brain_tools import ToolCalls

    claude = ActingClaude('AKTION {"name": "telegram_send", "arguments": {"text": "Live-Test läuft"}}')
    llm = VoiceLLM(_router(), key=lambda name: None, soul="p", claude=claude)
    (calls,) = _calls(llm, [{"role": "user", "content": "Schreib mir über Telegram, dass der Test läuft"}])
    assert isinstance(calls, ToolCalls)
    assert calls.calls[0].name == "telegram_send" and json.loads(calls.calls[0].arguments) == {
        "text": "Live-Test läuft"
    }
    assert "<werkzeuge>" in claude.asked[0] and "telegram_send" in claude.asked[0]


@pytest.mark.parametrize(
    "answer",
    ['AKTION {"name": "shell_run", "arguments": {"command": "del *"}}', "AKTION {kaputt", "Gern."],
)
def test_only_an_offered_tool_becomes_a_call(answer: str) -> None:
    from ace_desktop.voice.brain_tools import ToolCalls

    llm = VoiceLLM(_router(), key=lambda name: None, soul="p", claude=ActingClaude(answer))
    pieces = _calls(llm, [{"role": "user", "content": "Schreib mir über Telegram"}])
    assert not any(isinstance(p, ToolCalls) for p in pieces)


def test_an_action_after_a_sentence_still_runs_and_nothing_raw_is_spoken() -> None:
    """Live 28.11. 11:33: „Glückwunsch zum nächsten Gewinn! … AKTION {…}“ was read out as it was."""
    from ace_desktop.voice.brain_tools import ToolCalls

    answer = 'Glückwunsch! Ich prüfe kurz.\n\nAKTION {"name": "telegram_send", "arguments": {"text": "x"}}'
    llm = VoiceLLM(_router(), key=lambda name: None, soul="p", claude=ActingClaude(answer))
    (calls,) = _calls(llm, [{"role": "user", "content": "Schreib mir über Telegram"}])
    assert isinstance(calls, ToolCalls) and calls.calls[0].name == "telegram_send"


@pytest.mark.parametrize(
    "answer",
    ['Mach ich.\nAKTION {"name": "shell_run", "arguments": {}}', "AKTION {kaputt", '`AKTION {"name": 1}`'],
)
def test_an_action_ace_cannot_run_is_never_read_out(answer: str) -> None:
    llm = VoiceLLM(_router(), key=lambda name: None, soul="p", claude=ActingClaude(answer))
    spoken = "".join(p for p in _calls(llm, [{"role": "user", "content": "Mach was"}]) if isinstance(p, str))
    from ace_desktop.voice.brain import NO_SUCH_TOOL

    assert spoken == NO_SUCH_TOOL  # never the raw line, never „Mach ich.“ when nothing ran (Codex r2)


def test_after_a_tool_round_claude_is_not_asked_again() -> None:
    claude = ActingClaude("Gern.")
    llm = VoiceLLM(_router(), key=lambda name: None, soul="p", claude=claude)
    messages = [
        {"role": "user", "content": "Schreib mir über Telegram"},
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "tool", "tool_call_id": "claude_0", "content": "Ist bei dir in Telegram."},
    ]
    assert _calls(llm, messages) == [] and claude.asked == []


def test_a_malformed_action_name_is_rejected_not_crashed() -> None:
    from ace_desktop.voice.brain import _claude_action

    assert _claude_action('AKTION {"name": ["telegram_send"], "arguments": {}}', {"telegram_send"}) is None


def test_the_fallback_brain_feeds_the_subscription_watch(
    session: ClaudeSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLAN §7 Abo-Wächter: a limit of the voice fallback shows in the status bar; a good answer clears it."""
    from ace_desktop import limits

    watch = limits.LimitWatch()
    monkeypatch.setattr(limits, "WATCH", watch)

    async def scenario() -> None:
        with pytest.raises(RuntimeError):
            await _collect(session.ask("fehler"))
        assert watch.state("claude").state == "limit"
        await _collect(session.ask("wieder da"))
        assert watch.state("claude").state == "ok"
        await session.close()

    asyncio.run(scenario())
