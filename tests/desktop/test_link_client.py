"""M5a end to end: the real desktop client against the real core link server over a WebSocket."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import aiohttp
import pytest
from ace_core.link_server import CLOSE_UNAUTHORIZED, LinkServer
from ace_desktop.link_client import LinkClient, LinkClosed
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.link import Outbox
from ace_kernel.sync import SessionLedger
from ace_protocol import Envelope
from aiohttp.test_utils import TestServer

PC = "node-pc"
DEVICE = "desktop-noah"


def _error(code: str) -> dict[str, object]:
    return {"code": code, "message_de": code, "retryable": False}


class World:
    def __init__(self) -> None:
        core_db = Database()
        self.registry = DeviceRegistry(core_db)
        self.core_outbox = Outbox(core_db, sender="core")
        self.core_got: list[Envelope] = []
        token = self.registry.enroll(self.registry.issue_enrollment(DEVICE, PC), PC).token

        async def whois(ip: str | None) -> str | None:
            return PC

        async def core_dispatch(device: str, envelope: Envelope) -> None:
            self.core_got.append(envelope)

        self.server = LinkServer(
            self.registry, SessionLedger(core_db), self.core_outbox, whois, core_dispatch, poll_s=0.02
        )
        self.desktop_got: list[Envelope] = []

        self.desktop_fails = 0

        async def desktop_dispatch(envelope: Envelope) -> None:
            if self.desktop_fails:
                self.desktop_fails -= 1
                raise RuntimeError("PC-Warteschlange kurz weg")
            self.desktop_got.append(envelope)

        self.desktop_db = Database()
        self.token = token
        self._desktop_dispatch = desktop_dispatch

    def client(self, url: str) -> LinkClient:
        return LinkClient(
            url, DEVICE, lambda: self.token, self.desktop_db, self._desktop_dispatch, poll_s=0.02
        )


@asynccontextmanager
async def running(world: World) -> AsyncIterator[str]:
    server = TestServer(world.server.app())
    await server.start_server()
    try:
        yield str(server.make_url("/link"))
    finally:
        await server.close()


async def _until(condition, timeout: float = 3.0) -> None:  # noqa: ANN001
    for _ in range(int(timeout / 0.02)):
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("Bedingung nicht erreicht")


def test_both_directions_deliver_once_and_both_outboxes_empty() -> None:
    world = World()

    async def scenario() -> None:
        async with running(world) as url, aiohttp.ClientSession() as http:
            client = world.client(url)
            client.outbox.put("core", "error", _error("FROM_DESKTOP"))
            world.core_outbox.put(DEVICE, "error", _error("FROM_CORE"))
            task = asyncio.create_task(client.session(http))
            await _until(lambda: world.core_got and world.desktop_got)
            await _until(
                lambda: client.outbox.pending("core") == 0 and world.core_outbox.pending(DEVICE) == 0
            )
            assert client.online
            task.cancel()
            with pytest.raises((asyncio.CancelledError, LinkClosed)):
                await task
            assert not client.online
        assert [e.payload.code for e in world.core_got] == ["FROM_DESKTOP"]  # type: ignore[union-attr]
        assert [e.payload.code for e in world.desktop_got] == ["FROM_CORE"]  # type: ignore[union-attr]

    asyncio.run(scenario())


def test_a_reconnect_resumes_and_delivers_what_came_meanwhile() -> None:
    world = World()

    async def scenario() -> None:
        async with running(world) as url, aiohttp.ClientSession() as http:
            client = world.client(url)
            world.core_outbox.put(DEVICE, "error", _error("FIRST"))
            task = asyncio.create_task(client.session(http))
            await _until(lambda: len(world.desktop_got) == 1)
            task.cancel()
            with pytest.raises((asyncio.CancelledError, LinkClosed)):
                await task
            world.core_outbox.put(DEVICE, "error", _error("WHILE_OFFLINE"))
            task = asyncio.create_task(client.session(http))  # new session, resume = the old one
            await _until(lambda: len(world.desktop_got) >= 2)
            await asyncio.sleep(0.2)
            task.cancel()
            with pytest.raises((asyncio.CancelledError, LinkClosed)):
                await task
        codes = [e.payload.code for e in world.desktop_got]  # type: ignore[union-attr]
        assert codes == ["FIRST", "WHILE_OFFLINE"]  # nothing twice, nothing lost
        assert world.core_outbox.pending(DEVICE) == 0

    asyncio.run(scenario())


def test_a_revoked_device_stops_trying() -> None:
    world = World()
    world.registry.revoke(DEVICE)

    async def scenario() -> None:
        async with running(world) as url, aiohttp.ClientSession() as http:
            client = world.client(url)
            with pytest.raises(LinkClosed) as closed:
                await asyncio.wait_for(client.session(http), 3)
            assert closed.value.code == CLOSE_UNAUTHORIZED
            await asyncio.wait_for(client.run(), 3)  # returns instead of hammering the core
            assert not client.online

    asyncio.run(scenario())


def test_without_a_device_token_nothing_is_sent() -> None:
    world = World()
    world.token = ""

    async def scenario() -> None:
        async with running(world) as url, aiohttp.ClientSession() as http:
            with pytest.raises(LinkClosed):
                await world.client(url).session(http)

    asyncio.run(scenario())


def test_a_command_the_pc_failed_to_take_is_delivered_again_not_dropped() -> None:
    """Codex review 2026-09-24: a failed dispatch on the PC used to count as received — the core's resend
    was then acknowledged as a duplicate and the command never ran."""
    world = World()
    world.desktop_fails = 1

    async def scenario() -> None:
        async with running(world) as url, aiohttp.ClientSession() as http:
            client = world.client(url)
            world.core_outbox.put(DEVICE, "error", _error("POSTE_VIDEO"))
            first = asyncio.create_task(client.session(http))
            with contextlib.suppress(asyncio.CancelledError, LinkClosed, TimeoutError):
                await asyncio.wait_for(first, 3)  # the failed dispatch ends this session
            task = asyncio.create_task(client.session(http))  # reconnect: the core sends it again
            await _until(lambda: len(world.desktop_got) == 1)
            await _until(lambda: world.core_outbox.pending(DEVICE) == 0)
            task.cancel()
            with pytest.raises((asyncio.CancelledError, LinkClosed)):
                await task
        assert [e.payload.code for e in world.desktop_got] == ["POSTE_VIDEO"]  # type: ignore[union-attr]

    asyncio.run(scenario())


def test_every_session_calls_the_connect_hooks_and_a_broken_one_costs_nothing() -> None:
    """PLAN §13 „bei jeder Verbindung“: the brain snapshot hangs on ``on_connect``."""
    world = World()
    called: list[str] = []

    def broken() -> None:
        called.append("broken")
        raise RuntimeError("kaputt")

    async def scenario() -> None:
        async with running(world) as url, aiohttp.ClientSession() as http:
            client = world.client(url)
            client.on_connect += [broken, lambda: called.append("snapshot")]
            client.outbox.put("core", "error", _error("AFTER_HOOKS"))
            for _ in range(2):  # a reconnect calls them again
                task = asyncio.create_task(client.session(http))
                await _until(lambda: client.online and world.core_got)  # the session carries on after them
                task.cancel()
                with pytest.raises((asyncio.CancelledError, LinkClosed)):
                    await task
        assert called == ["broken", "snapshot", "broken", "snapshot"]
        assert [e.payload.code for e in world.core_got] == ["AFTER_HOOKS"]  # type: ignore[union-attr]

    asyncio.run(scenario())
