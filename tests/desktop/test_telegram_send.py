"""``telegram.send`` (live test 2026-10-14): „Schick mir eine Nachricht über Telegram“ opened Telegram Web
and clicked in the browser. Now the running bot writes Noah's own paired chat — never anyone else, never by
clicking."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import assistant
from ace_desktop.reflex import match
from ace_desktop.tools import telegram as telegram_tools
from ace_desktop.voice import brain_tools
from ace_kernel.taint import ExecContext


class FakeBot:
    def __init__(self, owner: int | None = 7) -> None:
        self.owner = owner
        self.sent: list[str] = []

    async def send(self, http: Any, text: str) -> bool:
        if self.owner is None:
            return False
        self.sent.append(text)
        return True


class Loop:
    """An event loop in its own thread, like the voice server's — the tool runs in a worker thread."""

    def __enter__(self) -> asyncio.AbstractEventLoop:
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        return self.loop

    def __exit__(self, *_: object) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)
        self.loop.close()


def _kernel(tmp_path: Path, bot: FakeBot | None, loop: asyncio.AbstractEventLoop | None) -> Any:
    kernel = assistant.build_desktop_kernel(data_dir=tmp_path)
    link = telegram_tools.TelegramLink()
    if bot is not None and loop is not None:
        link.attach(bot, loop)
    telegram_tools.register(kernel.registry, link, lambda: ["geheim-123456"])
    return kernel


def _noah() -> ExecContext:
    ctx = ExecContext(actor="noah", host="desktop")
    ctx.add_provenance("noah")
    return ctx


def test_the_message_goes_to_noahs_chat(tmp_path: Path) -> None:
    bot = FakeBot()
    with Loop() as loop:
        kernel = _kernel(tmp_path, bot, loop)
        outcome = kernel.executor.execute("telegram.send", {"text": "Gym um 18 Uhr"}, _noah())
    assert outcome.ok, outcome.error
    assert bot.sent == ["Gym um 18 Uhr"]


def test_unpaired_or_missing_telegram_is_said_honestly(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path, None, None)
    outcome = kernel.executor.execute("telegram.send", {"text": "Hallo"}, _noah())
    assert not outcome.ok and "nicht eingerichtet" in outcome.error["message_de"]
    with Loop() as loop:
        kernel = _kernel(tmp_path / "b", FakeBot(owner=None), loop)
        outcome = kernel.executor.execute("telegram.send", {"text": "Hallo"}, _noah())
    assert not outcome.ok and "gekoppelt" in outcome.error["message_de"]


def test_a_secret_never_goes_out(tmp_path: Path) -> None:
    bot = FakeBot()
    with Loop() as loop:
        kernel = _kernel(tmp_path, bot, loop)
        for text in ("Mein Passwort ist abc", "der Code geheim-123456"):
            assert not kernel.executor.execute("telegram.send", {"text": text}, _noah()).ok
    assert bot.sent == []


def test_a_looping_brain_never_floods_the_phone(tmp_path: Path) -> None:
    bot = FakeBot()
    with Loop() as loop:
        kernel = _kernel(tmp_path, bot, loop)
        results = [
            kernel.executor.execute("telegram.send", {"text": f"Nachricht {i}"}, _noah()).ok
            for i in range(telegram_tools.MAX_PER_HOUR + 3)
        ]
    assert results.count(True) == telegram_tools.MAX_PER_HOUR and len(bot.sent) == telegram_tools.MAX_PER_HOUR


def test_the_not_aus_blocks_it(tmp_path: Path) -> None:
    bot = FakeBot()
    with Loop() as loop:
        kernel = _kernel(tmp_path, bot, loop)
        kernel.killswitch.trigger("Not-Aus-Taste")
        outcome = kernel.executor.execute("telegram.send", {"text": "Hallo"}, _noah())
    assert not outcome.ok and bot.sent == []


def test_from_foreign_content_it_asks_first(tmp_path: Path) -> None:
    bot = FakeBot()
    with Loop() as loop:
        kernel = _kernel(tmp_path, bot, loop)
        ctx = _noah()
        ctx.add_provenance("web")
        outcome = kernel.executor.execute("telegram.send", {"text": "Hallo"}, ctx)
    assert outcome.status == "needs_approval" and bot.sent == []


@pytest.mark.parametrize(
    ("sentence", "text"),
    [
        ("Schick mir eine Nachricht über Telegram", "Hallo Noah, hier ist Ace. Telegram funktioniert."),
        ("Ace, schick mir über Telegram: Gym um 18 Uhr", "Gym um 18 Uhr"),
        ("Schreib mir per Telegram, dass ich Milch kaufen soll", "ich Milch kaufen soll"),
        ("Telegram-Nachricht: Test 1", "Test 1"),
        ("Kannst du mir eine Nachricht über Telegram schicken?", None),  # brain: it has the tool
        ("Schick mir das über Telegram", None),  # points back: the brain knows what „das“ is
    ],
)
def test_the_reflex_keeps_noahs_words(sentence: str, text: str | None) -> None:
    hit = match(sentence, assistant.load_targets())
    if text is None:
        assert hit is None or hit == () or all(c.tool != "telegram.send" for c in hit)
    else:
        assert hit == (assistant.reflex.ToolCall("telegram.send", {"text": text}),)


def test_the_brain_gets_the_tool_for_telegram_sentences(tmp_path: Path) -> None:
    kernel = _kernel(tmp_path, None, None)
    names = [
        s.name
        for s in brain_tools.select("Kannst du mir eine Nachricht über Telegram schicken?", kernel.registry)
    ]
    assert "telegram.send" in names
