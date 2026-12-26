"""M5: the core link inside the Ace service — only when enrolled, only to a Tailscale IP, durable inbox."""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiohttp
import pytest
from ace_desktop import core_link, link_setup
from ace_kernel.db import Database
from ace_kernel.link import make_envelope
from ace_protocol import dump_json, parse_envelope


@pytest.mark.parametrize(
    ("url", "ws"),
    [("http://100.101.1.1:8770", "ws://100.101.1.1:8770/link"),
     ("http://100.101.1.1:8770/", "ws://100.101.1.1:8770/link"),
     ("https://100.64.0.9", "wss://100.64.0.9/link"),
     ("http://[fd7a:115c:a1e0::5]:8770", "ws://[fd7a:115c:a1e0::5]:8770/link")],
)  # fmt: skip
def test_a_tailscale_ip_becomes_the_link_url(url: str, ws: str) -> None:
    assert core_link.link_url(url) == ws


@pytest.mark.parametrize(
    "url",
    ["http://203.0.113.5:8770", "http://192.168.1.2:8770", "http://127.0.0.1:8770", "http://ace.tail1.ts.net",
     "http://evil.example", "ftp://100.101.1.1", "http://user:pw@100.101.1.1", "http://100.101.1.1/x",
     "http://100.101.1.1?a=1", "http://100.128.0.1", "100.101.1.1:8770", "", "http://[::1]:8770",
     "http://100.101.1.1:99999", "http://@100.101.1.1:8770", "http://[fd7a:115c:a1e0::5%eth0]:8770"],
)  # fmt: skip
def test_the_device_token_never_goes_outside_the_tailnet(url: str) -> None:
    with pytest.raises(core_link.LinkConfigError):
        core_link.link_url(url)


def test_join_refuses_a_foreign_core_before_sending_anything() -> None:
    with pytest.raises(RuntimeError, match="Tailscale|Tailnet"):
        asyncio.run(link_setup.join("http://203.0.113.5:8770", "code"))


FP = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
LINK = {"core_url": "https://100.101.1.1:8770", "device_id": "pc", "core_node": "nCore1CNTRL", "core_fp": FP}


def test_nothing_starts_without_enrollment_token_or_with_a_bad_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    db = Database(tmp_path / "desktop.db")
    monkeypatch.setattr(core_link, "load_link", lambda: None)
    assert core_link.build(db) is None
    monkeypatch.setattr(core_link.keys, "get", lambda name: None)
    assert core_link.build(db, link=LINK) is None
    monkeypatch.setattr(core_link.keys, "get", lambda name: "tok" if name == "ACE_DEVICE_TOKEN" else None)
    assert core_link.build(db, link={**LINK, "core_url": "http://203.0.113.5:8770"}) is None
    assert core_link.build(db, link={k: v for k, v in LINK.items() if k != "device_id"}) is None
    assert core_link.build(db, link={k: v for k, v in LINK.items() if k != "core_node"}) is None  # unpinned
    assert core_link.build(db, link={k: v for k, v in LINK.items() if k != "core_fp"}) is None  # no cert pin
    assert core_link.build(db, link={**LINK, "core_fp": "zz"}) is None
    assert core_link.build(db, link={**LINK, "core_url": "http://100.101.1.1:8770"}) is None  # no TLS
    client = core_link.build(db, link=LINK)
    assert client is not None and client.online is False


@pytest.mark.parametrize("seen", [None, "nOther2CNTRL"])
def test_no_connection_while_the_ip_is_not_our_core_node(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seen: str | None
) -> None:
    """Codex review: a 100.x address alone proves nothing (Tailscale down, a CGNAT route) — the token goes out
    only while our own tailnet's whois names the node pinned at enrollment."""
    monkeypatch.setattr(core_link.keys, "get", lambda name: "tok")
    asked: list[str | None] = []

    async def whois(ip: str | None) -> str | None:
        asked.append(ip)
        return seen

    client = core_link.build(Database(tmp_path / "desktop.db"), link=LINK, whois=whois)
    assert client is not None

    async def scenario() -> None:
        async with aiohttp.ClientSession() as http:
            with pytest.raises(ConnectionError):
                await client.session(http)

    asyncio.run(scenario())
    assert asked == ["100.101.1.1"]


def test_join_refuses_a_core_tailscale_does_not_know() -> None:
    async def whois(ip: str | None) -> str | None:
        return None

    with pytest.raises(RuntimeError, match="Tailscale"):
        asyncio.run(link_setup.join("https://100.101.1.1:8770", f"code.{FP}", whois=whois))


def test_a_redirect_on_the_upgrade_never_gets_the_token() -> None:
    """Codex review: aiohttp follows redirects on the WebSocket upgrade — the handshake (with the device
    token) must never reach the host a redirect names."""
    from ace_desktop.link_client import LinkClient
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    heard: list[str] = []

    async def foreign(request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            heard.append(message.data)
        return ws

    async def scenario() -> None:
        evil = web.Application()
        evil.router.add_get("/link", foreign)
        evil_server = TestServer(evil)
        await evil_server.start_server()

        async def bounce(request: web.Request) -> web.Response:
            raise web.HTTPTemporaryRedirect(str(evil_server.make_url("/link")))

        core = web.Application()
        core.router.add_get("/link", bounce)
        core_server = TestServer(core)
        await core_server.start_server()
        try:
            url = str(core_server.make_url("/link")).replace("http://", "ws://")
            client = LinkClient(url, "pc", lambda: "SECRET-TOKEN", Database(), _noop, poll_s=0.02)
            async with aiohttp.ClientSession() as http:
                with pytest.raises((ConnectionError, aiohttp.ClientError)):
                    await client.session(http)
            await asyncio.sleep(0.1)
        finally:
            await core_server.close()
            await evil_server.close()

    asyncio.run(scenario())
    assert not any("SECRET-TOKEN" in h for h in heard) and heard == []


async def _noop(envelope: object) -> None:
    pass


def test_the_inbox_keeps_each_core_message_once(tmp_path: Path) -> None:
    db = Database(tmp_path / "desktop.db")
    inbox = core_link.DesktopInbox(db)
    envelope = parse_envelope(
        dump_json(
            make_envelope(
                kind="error", payload={"code": "X", "message_de": "x", "retryable": False},
                sender="core", recipient="pc", session_id="s1", seq=1,
            )
        )
    )  # fmt: skip
    asyncio.run(inbox.dispatch(envelope))
    asyncio.run(inbox.dispatch(envelope))
    assert [r["kind"] for r in core_link.DesktopInbox(Database(tmp_path / "desktop.db")).pending()] == [
        "error"
    ]


@pytest.mark.parametrize(
    ("url", "code"),
    [("http://100.101.1.1:8770", "code." + "a" * 64),  # no TLS
     ("https://100.101.1.1:8770", "code"),  # no fingerprint
     ("https://100.101.1.1:8770", "code.1234"),  # broken fingerprint
     ("https://100.101.1.1:8770", "." + "a" * 64)],  # no secret
)  # fmt: skip
def test_join_needs_https_and_the_certificate_pin_from_the_code(url: str, code: str) -> None:
    async def whois(ip: str | None) -> str | None:
        raise AssertionError("never asked: the code is refused first")

    with pytest.raises(RuntimeError):
        asyncio.run(link_setup.join(url, code, whois=whois))


def test_the_link_talks_only_to_the_pinned_core_certificate(tmp_path: Path) -> None:
    """Codex review round 2: a whois answer does not authenticate the socket — TLS with the core's own
    certificate, pinned at enrollment, does. Real core (serve + TLS on loopback), real link client."""
    import socket

    from ace_core.serve import build, serve
    from ace_core.tls import ensure, fingerprint
    from ace_desktop.link_client import LinkClient

    async def whois(ip: str | None) -> str | None:
        return "nPc1CNTRL" if ip in ("127.0.0.1", "::1") else None

    core = build(tmp_path / "core", whois)
    token = core.registry.enroll(core.registry.issue_enrollment("pc", "nPc1CNTRL"), "nPc1CNTRL").token
    good = fingerprint(ensure(tmp_path / "core")[1])
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"wss://127.0.0.1:{port}/link"

    async def scenario() -> tuple[bool, bool]:
        ready = asyncio.Event()
        server = asyncio.create_task(serve(core, "127.0.0.1", port, ready=ready))
        await asyncio.wait_for(ready.wait(), 10)
        try:
            async with aiohttp.ClientSession() as http:
                wrong = LinkClient(url, "pc", lambda: token, Database(), _noop, poll_s=0.02,
                                   tls=core_link.pinned("b" * 64))  # fmt: skip
                with pytest.raises(aiohttp.ServerFingerprintMismatch):
                    await wrong.session(http)
                right = LinkClient(url, "pc", lambda: token, Database(), _noop, poll_s=0.02,
                                   tls=core_link.pinned(good))  # fmt: skip
                task = asyncio.create_task(right.session(http))
                for _ in range(100):
                    if right.online:
                        break
                    await asyncio.sleep(0.05)
                online = right.online
                task.cancel()
                with pytest.raises(BaseException):  # noqa: B017 — cancelled or closed, either ends it
                    await task
                return wrong.online, online
        finally:
            server.cancel()
            with pytest.raises(asyncio.CancelledError):
                await server

    assert asyncio.run(scenario()) == (False, True)
