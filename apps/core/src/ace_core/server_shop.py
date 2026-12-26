"""New orders reach Noah when the PC is off (M5d, PLAN §14 „Polling (Orders alle 5 min)“, Bauliste 4).

The core polls Shopify with the same cursor logic as the PC (``poll_orders``), but asks only for
``Q_ORDER_SIGNS``: id, order number, times, test flag. Customer names, notes, amounts and items stay on the PC
(customer data is ``sensitive``, the server has no use for it). The PC keeps its own poll and its own
pipeline; nothing here changes the shop.

A connected PC says new orders itself, so the core stays quiet then and only marks them. An order that lands
in the moment the PC goes down is not lost: the PC's own store announces it at its next start. With no PC,
the core sends one fixed sentence by Telegram, at least once (a failed send is tried again next round).
Nothing is fetched or said while the Not-Aus holds.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from loguru import logger

from .shopify import Q_ORDER_SIGNS, ShopClient, ShopStore, poll_orders

CHANNEL = "telegram"
SERVER_NOTE = "(Vom Server — der PC ist aus.)"


def order_text(count: int) -> str:
    what = "Eine neue Bestellung ist" if count == 1 else f"{count} neue Bestellungen sind"
    return f"{what} eingegangen — Details im Shop-Fenster, sobald der PC an ist.\n\n{SERVER_NOTE}"


class ServerShop:
    def __init__(
        self,
        store: ShopStore,
        client: ShopClient,
        send: Callable[[str], Awaitable[bool]],
        *,
        pc_here: Callable[[], bool],
        clock: Callable[[], datetime],
        killswitch: Any,
        poll_s: float,
    ) -> None:
        self._store = store
        self._client = client
        self._send = send
        self._pc_here = pc_here
        self._clock = clock
        self._kill = killswitch
        self._poll_s = poll_s
        self._stop = asyncio.Event()

    async def tick(self) -> int:
        """One round: fetch, then say what is new. Returns how many orders Noah was told about."""
        if self._kill.is_set():
            return 0
        await asyncio.to_thread(
            poll_orders, self._store, self._client, clock=self._clock, document=Q_ORDER_SIGNS,
            go=lambda: not self._kill.is_set(),
        )  # fmt: skip
        orders = await asyncio.to_thread(self._store.unannounced, CHANNEL)
        real = [o.id for o in orders if not o.test]
        tests = [o.id for o in orders if o.test]
        if self._pc_here():
            real, tests = [], real + tests  # the PC says them itself
        if tests:
            await asyncio.to_thread(self._store.mark_delivered, CHANNEL, tests)
        if not real or self._kill.is_set():
            return 0
        if not await self._send(order_text(len(real))):
            return 0  # not paired or stopped right before: told next round
        await asyncio.to_thread(self._store.mark_delivered, CHANNEL, real)
        return len(real)

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock
                logger.warning(f"Bestell-Abruf auf dem Server gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._poll_s)

    def stop(self) -> None:
        self._stop.set()
