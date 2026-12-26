"""M5a: the core's link endpoint over a real WebSocket — auth by Tailscale node + device token, ingress gate,
cumulative acks, outbox delivery, resume, revoke mid-session."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import aiohttp
from ace_core.link_server import CLOSE_PROTOCOL, CLOSE_REPLACED, CLOSE_UNAUTHORIZED, LinkServer
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.link import Outbox, make_envelope
from ace_kernel.sync import SessionLedger
from ace_protocol import PROTOCOL_VERSION, Envelope, dump_json
from aiohttp.test_utils import TestServer

PC = "node-pc"
DEVICE = "desktop-noah"


class Core:
    def __init__(self, node_of_localhost: str | None = PC) -> None:
        db = Database()
        self.registry = DeviceRegistry(db)
        self.ledger = SessionLedger(db)
        self.outbox = Outbox(db, sender="core")
        self.dispatched: list[Envelope] = []
        self.token = self.registry.enroll(self.registry.issue_enrollment(DEVICE, PC), PC).token

        async def whois(ip: str | None) -> str | None:
            return node_of_localhost if ip in ("127.0.0.1", "::1") else None

        self.fail_next = 0

        async def dispatch(device: str, envelope: Envelope) -> None:
            if self.fail_next:
                self.fail_next -= 1
                raise RuntimeError("Warteschlange kurz nicht erreichbar")
            self.dispatched.append(envelope)

        self.server = LinkServer(self.registry, self.ledger, self.outbox, whois, dispatch, poll_s=0.02)


@asynccontextmanager
async def running(core: Core) -> AsyncIterator[str]:
    server = TestServer(core.server.app())
    await server.start_server()
    try:
        yield str(server.make_url("/link"))
    finally:
        await server.close()


def _hello(token: str, session: str, resume: dict[str, Any] | None = None) -> str:
    return dump_json(
        make_envelope(
            kind="handshake",
            payload={
                "device_id": DEVICE,
                "device_token": token,
                "protocol_version": PROTOCOL_VERSION,
                "capabilities": ["voice"],
                "session_id": session,
                "resume": resume,
            },
            sender=DEVICE,
            recipient="core",
            session_id=session,
            seq=0,
        )
    )


def _error(session: str, seq: int, code: str, sender: str = DEVICE) -> str:
    return dump_json(
        make_envelope(
            kind="error",
            payload={"code": code, "message_de": code, "retryable": False},
            sender=sender,
            recipient="core",
            session_id=session,
            seq=seq,
        )
    )


async def _next(ws: aiohttp.ClientWebSocketResponse, kind: str) -> dict[str, Any]:
    while True:
        message = await asyncio.wait_for(ws.receive(), 3)
        assert message.type == aiohttp.WSMsgType.TEXT, message
        data = json.loads(message.data)
        if data["kind"] == kind:
            return data


async def _closed_with(ws: aiohttp.ClientWebSocketResponse) -> int:
    message = await asyncio.wait_for(ws.receive(), 3)
    while message.type == aiohttp.WSMsgType.TEXT:  # an outbox flush may still be in flight
        message = await asyncio.wait_for(ws.receive(), 3)
    assert message.type == aiohttp.WSMsgType.CLOSE, message
    return int(message.data)


def run(scenario: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(scenario())


def test_an_unknown_tailscale_peer_is_refused_before_the_socket_opens() -> None:
    core = Core(node_of_localhost=None)

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            async with http.get(url) as response:
                assert response.status == 403

    run(scenario)


def test_a_wrong_token_is_closed_as_unauthorized() -> None:
    core = Core()

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello("x" * 32, "sess-1"))
            assert await _closed_with(ws) == CLOSE_UNAUTHORIZED

    run(scenario)


def test_messages_are_dispatched_once_and_acknowledged_cumulatively() -> None:
    core = Core()

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-1"))
            assert (await _next(ws, "ack"))["payload"] == {"session_id": "sess-1", "acked_seq": 0}
            await ws.send_str(_error("sess-1", 1, "A"))
            assert (await _next(ws, "ack"))["payload"]["acked_seq"] == 1
            await ws.send_str(_error("sess-1", 1, "A"))  # resent duplicate
            assert (await _next(ws, "ack"))["payload"]["acked_seq"] == 1
            await ws.close()
        assert [e.payload.code for e in core.dispatched] == ["A"]  # type: ignore[union-attr]

    run(scenario)


def test_another_devices_counters_cannot_be_touched() -> None:
    core = Core()

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-1"))
            await _next(ws, "ack")
            await ws.send_str(_error("sess-1", 1, "X", sender="laptop-fremd"))
            assert await _closed_with(ws) == CLOSE_PROTOCOL
        assert core.dispatched == []
        assert core.ledger.ack("laptop-fremd", "sess-1") is None  # its counters were never moved

    run(scenario)


def test_the_core_delivers_its_outbox_and_forgets_what_the_device_acked() -> None:
    core = Core()
    for code in ("C1", "C2"):
        core.outbox.put(DEVICE, "error", {"code": code, "message_de": code, "retryable": False})

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-1"))
            got = [await _next(ws, "error"), await _next(ws, "error")]
            assert [g["payload"]["code"] for g in got] == ["C1", "C2"]
            ack = make_envelope(
                kind="ack",
                payload={"session_id": "sess-1", "acked_seq": got[0]["seq"]},  # only C1 persisted
                sender=DEVICE,
                recipient="core",
                session_id="sess-1",
                seq=1,
                ack_required=False,
            )
            await ws.send_str(dump_json(ack))
            await asyncio.sleep(0.1)
            await ws.close()
        assert core.outbox.pending(DEVICE) == 1

        async with running(core) as url, aiohttp.ClientSession() as http:  # reconnect: C2 comes again
            ws = await http.ws_connect(url)
            resume = {"session_id": "sess-1", "last_acked_seq": got[0]["seq"]}
            await ws.send_str(_hello(core.token, "sess-2", resume=resume))
            assert (await _next(ws, "error"))["payload"]["code"] == "C2"
            await ws.close()

    run(scenario)


def test_a_revoke_cuts_the_live_session() -> None:
    core = Core()

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-1"))
            await _next(ws, "ack")
            core.registry.revoke(DEVICE)
            await ws.send_str(_error("sess-1", 1, "AFTER_REVOKE"))
            assert await _closed_with(ws) == CLOSE_UNAUTHORIZED
        assert core.dispatched == []

    run(scenario)


def test_a_revoke_also_stops_delivery_to_a_silent_device() -> None:
    """Critical finding: the device sends nothing after the revoke — heartbeats alone keep the socket open."""
    core = Core()

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-1"))
            await _next(ws, "ack")
            core.registry.revoke(DEVICE)
            core.outbox.put(DEVICE, "error", {"code": "SECRET_CMD", "message_de": "x", "retryable": False})
            got: list[str] = []
            while True:
                message = await asyncio.wait_for(ws.receive(), 3)
                if message.type != aiohttp.WSMsgType.TEXT:
                    break
                got.append(json.loads(message.data)["kind"])
            assert message.type == aiohttp.WSMsgType.CLOSE and message.data == CLOSE_UNAUTHORIZED
            assert "error" not in got  # the command queued after the revoke never left the core
        assert core.outbox.pending(DEVICE) == 1

    run(scenario)


def test_a_second_session_of_the_same_device_replaces_the_first() -> None:
    core = Core()
    core.outbox.put(DEVICE, "error", {"code": "ONCE", "message_de": "x", "retryable": False})

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            first = await http.ws_connect(url)
            await first.send_str(_hello(core.token, "sess-1"))
            await _next(first, "error")
            second = await http.ws_connect(url)
            await second.send_str(_hello(core.token, "sess-2"))
            assert await _closed_with(first) == CLOSE_REPLACED  # only the newest session lives
            assert (await _next(second, "error"))["payload"]["code"] == "ONCE"  # resent once, on the live one
            await second.close()

    run(scenario)


def test_a_message_that_failed_to_dispatch_is_not_taken_for_a_duplicate() -> None:
    """Codex review 2026-09-24: the ledger moved before dispatch — a failed dispatch made the resent message
    look like a duplicate, it was acknowledged and never ran. Now: not handled = not received."""
    core = Core()
    core.fail_next = 1

    async def scenario() -> None:
        async with running(core) as url, aiohttp.ClientSession() as http:
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-1"))
            await _next(ws, "ack")
            await ws.send_str(_error("sess-1", 1, "A"))
            assert await _closed_with(ws) == CLOSE_PROTOCOL  # "retry": reconnect and send again
            ws = await http.ws_connect(url)
            resume = {"session_id": "sess-1", "last_acked_seq": 0}
            await ws.send_str(_hello(core.token, "sess-1", resume=resume))
            assert await _closed_with(ws) == CLOSE_PROTOCOL  # a reused session is refused (Codex 33.01)
            ws = await http.ws_connect(url)
            await ws.send_str(_hello(core.token, "sess-2", resume=resume))
            await _next(ws, "ack")
            await ws.send_str(_error("sess-2", 1, "A"))  # the same message again, in the new session
            assert (await _next(ws, "ack"))["payload"]["acked_seq"] == 1
            await ws.close()
        assert [e.payload.code for e in core.dispatched] == ["A"]  # type: ignore[union-attr]

    run(scenario)
