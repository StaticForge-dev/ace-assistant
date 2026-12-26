"""``telegram.send``: Ace writes Noah a message in his paired Telegram chat (live test 2026-10-14).

„Schick mir eine Nachricht über Telegram“ used to end in ``apps.open`` → web.telegram.org → ``pc.do`` clicking
in the browser. Now the running bot sends it — to Noah's own chat only (``TelegramBot.send`` refuses when no
chat is paired), never to anyone else, never by clicking.

* Registered at start, even without a bot: then it says honestly that Telegram is not set up.
* The tool runs in a worker thread; the message goes out on the server's event loop (max. 15 s).
* At most ``MAX_PER_HOUR`` messages per hour: a looping brain never floods Noah's phone.
* A secret never goes out (same check as the memory: token shapes, credential words, card digits).
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from ace_kernel.tools import ToolRegistry

from . import Spoken

MAX_TEXT = 3500
MAX_PER_HOUR = 20
SEND_TIMEOUT_S = 15.0


class TelegramSendError(RuntimeError):
    pass


class TelegramLink:
    """The running bot and its event loop — set once the voice server started Telegram."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._bot: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clock = clock
        self._sent: deque[float] = deque()
        self._lock = threading.Lock()

    def attach(self, bot: Any, loop: asyncio.AbstractEventLoop) -> None:
        self._bot, self._loop = bot, loop

    def paired(self) -> bool:
        bot = self._bot
        return bot is not None and getattr(bot, "owner", None) is not None

    def _take_slot(self) -> bool:
        with self._lock:
            now = self._clock()
            while self._sent and now - self._sent[0] > 3600:
                self._sent.popleft()
            if len(self._sent) >= MAX_PER_HOUR:
                return False
            self._sent.append(now)
            return True

    def send(self, text: str) -> None:
        bot, loop = self._bot, self._loop
        if bot is None or loop is None or loop.is_closed():
            raise TelegramSendError("Telegram ist hier nicht eingerichtet (TELEGRAM_BOT_TOKEN fehlt).")
        if getattr(bot, "owner", None) is None:
            raise TelegramSendError("Telegram ist noch nicht gekoppelt — `ace telegram pair` ausführen.")
        if not self._take_slot():
            raise TelegramSendError(f"Schon {MAX_PER_HOUR} Telegram-Nachrichten in der letzten Stunde.")
        from ..services import telegram_channel

        future = asyncio.run_coroutine_threadsafe(telegram_channel(bot)(text), loop)
        try:
            delivered = future.result(SEND_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — the URL holds the token: report the type only
            future.cancel()
            raise TelegramSendError(f"Telegram hat nicht geantwortet ({type(exc).__name__}).") from None
        if not delivered:
            raise TelegramSendError("Telegram ist noch nicht gekoppelt.")


def register(registry: ToolRegistry, link: TelegramLink, secrets: Callable[[], list[str]] = list) -> None:
    from .memory import looks_like_credential

    @registry.tool(domain="telegram", operation="send_noah", mutating=True, data_class_out="personal")
    def send(text: str) -> str:
        """Schickt Noah eine Nachricht in seinen Telegram-Chat mit Ace (nur an Noah, nie an andere).
        text: die Nachricht, wörtlich."""
        text = str(text or "").strip()
        if not text:
            raise TelegramSendError("Was soll in der Nachricht stehen?")
        if len(text) > MAX_TEXT:
            raise TelegramSendError("Die Nachricht ist zu lang für Telegram.")
        if looks_like_credential(text, secrets()):
            raise TelegramSendError("Zugangsdaten schicke ich nicht über Telegram.")
        link.send(text)
        return Spoken("Ist bei dir in Telegram.")
