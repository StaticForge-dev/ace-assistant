"""HUD hub (M4, PLAN §11): the desktop pushes windows and state to the connected Ace-OS HUDs.

The Electron MAIN process connects to ``ws://127.0.0.1:8766/api/hud`` (never the renderer) and forwards the
messages over IPC. Tools run in worker threads (the voice brain uses ``asyncio.to_thread``), so ``publish``
is thread-safe: it hands the send over to the event loop the hub was bound to.

Exactly ONE HUD at a time (M4 review): approval cards carry the nonce that decides them, so a second
connection with the same token would be able to read and answer Noah's approvals. A new HUD replaces the
old one (that is a restarted HUD, the normal case); the old socket is dropped.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Protocol

from loguru import logger

from .forms import FormSpecs

PUBLISH_TIMEOUT_S = 2.0


class Client(Protocol):
    async def send_str(self, data: str) -> None: ...
    @property
    def closed(self) -> bool: ...


class HudHub:
    def __init__(self) -> None:
        self._clients: set[Client] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._posted: set[asyncio.Task[int]] = set()  # post(): fire-and-forget broadcasts still running
        #: window id → the buttons the desktop put on it last time (Codex M8 part 2): a button the HUD
        #: names must be one of these — the renderer can never invent „post_ok:<any id>“
        self._issued: dict[str, frozenset[str]] = {}
        #: window id → the fields of the form the desktop sent (values are only taken for exactly these)
        self.forms = FormSpecs()
        #: bumped on every new HUD connection
        self.generation = 0

    def issued(self, window_id: str, action_id: str) -> bool:
        return action_id in self._issued.get(window_id, frozenset())

    def _remember_buttons(self, message: dict[str, Any]) -> None:
        payload = message.get("payload")
        if message.get("kind") not in ("window", "window.update") or not isinstance(payload, dict):
            return
        window_id, actions = payload.get("id"), payload.get("actions") or []
        self.forms.remember(payload)  # a live update replaces the form definition too (Codex)
        if isinstance(window_id, str) and isinstance(actions, list):
            issued = {a["id"] for a in actions if isinstance(a, dict) and isinstance(a.get("id"), str)}
            data = payload.get("data")
            entries = data.get("items") if payload.get("type") == "list" and isinstance(data, dict) else None
            if isinstance(entries, list):
                issued |= {
                    e["action"] for e in entries if isinstance(e, dict) and isinstance(e.get("action"), str)
                }
            self._issued[window_id] = frozenset(issued)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def add(self, client: Client) -> Client | None:
        """Takes over as THE HUD. Returns the client it replaced (the caller closes its socket)."""
        replaced = next(iter(self._clients), None)
        self._clients.clear()
        self._clients.add(client)
        self.generation += 1  # a new HUD: state that is only sent on change must be sent again
        logger.info("HUD verbunden" + (" (ersetzt die vorige Verbindung)" if replaced else ""))
        return replaced

    def remove(self, client: Client) -> None:
        self._clients.discard(client)
        logger.info(f"HUD getrennt ({len(self._clients)})")

    @property
    def connected(self) -> bool:
        return any(not client.closed for client in self._clients)

    async def broadcast(self, message: dict[str, Any]) -> int:
        """Send to every open HUD; returns how many received it."""
        text = json.dumps(message, ensure_ascii=False)
        self._remember_buttons(message)
        sent = 0
        for client in list(self._clients):
            if client.closed:
                self._clients.discard(client)
                continue
            try:
                await client.send_str(text)
                sent += 1
            except (ConnectionError, RuntimeError) as exc:
                logger.warning(f"HUD-Nachricht nicht zugestellt: {exc}")
                self._clients.discard(client)
        return sent

    def post(self, message: dict[str, Any]) -> bool:
        """Fire and forget from ANY thread, the loop's own included — never waits. For pictures (the brain
        galaxy's focus), never for facts: whether a client got it is unknown (Codex: the answer path)."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return False

        def start() -> None:
            task = loop.create_task(self.broadcast(message))
            self._posted.add(task)  # a task nobody holds may be collected half-way
            task.add_done_callback(self._posted.discard)

        try:
            loop.call_soon_threadsafe(start)
        except RuntimeError:  # the loop closed meanwhile
            return False
        return True

    def publish(self, message: dict[str, Any]) -> int:
        """Thread-safe broadcast for tools running outside the event loop. 0 = nobody received it."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return 0
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            raise RuntimeError("publish() aus dem Event-Loop-Thread: broadcast() awaiten")
        future = asyncio.run_coroutine_threadsafe(self.broadcast(message), loop)
        try:
            return future.result(timeout=PUBLISH_TIMEOUT_S)
        except TimeoutError:
            future.cancel()
            return 0
