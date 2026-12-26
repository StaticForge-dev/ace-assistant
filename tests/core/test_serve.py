"""M5: ``ace-core serve`` — Tailscale identity, bind guard, one app with link + artifacts + health, durable
inbox for the PC's messages."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest
from ace_core import cli as core_cli
from ace_core.serve import BindRefused, build, check_bind
from ace_core.tailscale import TailscaleError, Whois, in_tailnet, resolve_node
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import make_envelope
from ace_protocol import PROTOCOL_VERSION, dump_json
from aiohttp.test_utils import TestServer

PC = "nPcStable1CNTRL"
DEVICE = "desktop-noah"


def run(coro):  # noqa: ANN001, ANN201
    return asyncio.run(coro)


# --- Tailscale identity ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "inside"),
    [("100.101.102.103", True), ("100.64.0.1", True), ("100.128.0.1", False), ("192.168.1.10", False),
     ("127.0.0.1", False), ("fd7a:115c:a1e0::1", True), ("fd7a:115c:a1e1::1", False),
     ("::ffff:100.100.1.1", True), ("8.8.8.8", False), ("", False), (None, False), ("kein-ip", False)],
)  # fmt: skip
def test_only_tailnet_addresses_have_an_identity(address: str | None, inside: bool) -> None:
    assert in_tailnet(address) is inside


def _whois_answer(stable: object) -> bytes:
    return json.dumps({"Node": {"StableID": stable, "Name": "noah-pc.tail.ts.net."}}).encode()


def test_whois_returns_the_stable_id_and_asks_afresh_every_time() -> None:
    calls: list[list[str]] = []
    answer = {"id": PC}

    async def runner(argv: list[str]) -> bytes:
        calls.append(argv)
        return _whois_answer(answer["id"])

    whois = Whois(runner)
    assert run(whois("100.100.1.1")) == PC
    answer["id"] = "nOther9CNTRL"  # the address now belongs to another node: no stale identity
    assert run(whois("100.100.1.1")) == "nOther9CNTRL"
    assert calls == [["whois", "--json", "100.100.1.1"]] * 2  # fixed argv, no shell, no cache


@pytest.mark.parametrize(
    "answer",
    [b"kaputt", _whois_answer(None), _whois_answer("n x"), _whois_answer("ü" * 8), b'{"Node": "x"}', b"[]"],
)
def test_a_strange_whois_answer_is_no_identity(answer: bytes) -> None:
    async def runner(argv: list[str]) -> bytes:
        return answer

    assert run(Whois(runner)("100.100.1.1")) is None


def test_outside_the_tailnet_the_cli_is_never_asked_and_failures_are_not_cached() -> None:
    calls: list[list[str]] = []
    fail = {"on": True}

    async def runner(argv: list[str]) -> bytes:
        calls.append(argv)
        if fail["on"]:
            raise TailscaleError("weg")
        return _whois_answer(PC)

    whois = Whois(runner)
    assert run(whois("127.0.0.1")) is None and run(whois("192.168.0.2")) is None and calls == []
    assert run(whois("100.100.1.1")) is None
    fail["on"] = False
    assert run(whois("100.100.1.1")) == PC


STATUS = {
    "Peer": {
        "nodekey:a": {"ID": PC, "HostName": "NOAH-PC", "DNSName": "noah-pc.tail1234.ts.net."},
        "nodekey:b": {"ID": "nPhone2CNTRL", "HostName": "iphone", "DNSName": "iphone.tail1234.ts.net."},
        "nodekey:c": {"ID": "nTwin3CNTRL", "HostName": "twin", "DNSName": "twin.tail1234.ts.net."},
        "nodekey:d": {"ID": "nTwin4CNTRL", "HostName": "twin", "DNSName": "twin-1.tail1234.ts.net."},
    }
}


@pytest.mark.parametrize("name", ["noah-pc", "NOAH-PC", "noah-pc.tail1234.ts.net.", PC])
def test_enrollment_names_resolve_to_one_stable_id(name: str) -> None:
    async def runner(argv: list[str]) -> bytes:
        assert argv == ["status", "--json"]
        return json.dumps(STATUS).encode()

    assert run(resolve_node(name, runner)) == PC


@pytest.mark.parametrize("name", ["twin", "unbekannt", "", "   "])
def test_unknown_or_ambiguous_names_are_refused(name: str) -> None:
    async def runner(argv: list[str]) -> bytes:
        return json.dumps(STATUS).encode()

    with pytest.raises(TailscaleError):
        run(resolve_node(name, runner))


# --- bind guard -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.5", "203.0.113.7", "core.example", "localhost"])
def test_the_core_never_binds_outside_the_tailnet(host: str) -> None:
    with pytest.raises(BindRefused):
        check_bind(host)
    assert core_cli.main(["serve", "--host", host, "--data", "unused"]) == 2


@pytest.mark.parametrize("host", ["100.101.1.2", "fd7a:115c:a1e0::5", "127.0.0.1"])
def test_tailnet_and_loopback_may_be_bound(host: str) -> None:
    assert check_bind(host) == host


# --- the app ----------------------------------------------------------------------------------------------


def _core(tmp_path: Path, node: str | None = PC):  # noqa: ANN202
    async def whois(ip: str | None) -> str | None:
        return node if ip in ("127.0.0.1", "::1") else None

    return build(tmp_path / "core", whois, killswitch=KillSwitch())


def _hello(token: str, session: str) -> str:
    return dump_json(
        make_envelope(
            kind="handshake",
            payload={"device_id": DEVICE, "device_token": token, "protocol_version": PROTOCOL_VERSION,
                     "capabilities": ["voice"], "session_id": session, "resume": None},
            sender=DEVICE, recipient="core", session_id=session, seq=0,
        )
    )  # fmt: skip


def _error(session: str, seq: int) -> str:
    return dump_json(
        make_envelope(
            kind="error", payload={"code": "X", "message_de": "x", "retryable": False},
            sender=DEVICE, recipient="core", session_id=session, seq=seq,
        )
    )  # fmt: skip


def test_health_link_and_artifacts_share_one_app_behind_whois(tmp_path: Path) -> None:
    async def scenario() -> None:
        core = _core(tmp_path)
        token = core.registry.enroll(core.registry.issue_enrollment(DEVICE, PC), PC).token
        server = TestServer(core.app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(server.make_url("/health")) as r:
                    assert r.status == 200 and (await r.json())["ok"] is True
                async with http.get(server.make_url("/artifacts/a1")) as r:
                    assert r.status == 403  # no device token
                ws = await http.ws_connect(server.make_url("/link"))
                await ws.send_str(_hello(token, "s1"))
                await ws.send_str(_error("s1", 1))
                await ws.send_str(_error("s1", 1))  # resent duplicate: stored once
                for _ in range(20):
                    if core.inbox.pending():
                        break
                    await asyncio.sleep(0.05)
                await ws.close()
        finally:
            await server.close()
        rows = core.inbox.pending()
        assert [r["kind"] for r in rows] == ["error"] and rows[0]["device"] == DEVICE

    run(scenario())


def test_a_peer_without_tailnet_identity_gets_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        core = _core(tmp_path, node=None)
        server = TestServer(core.app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                for path in ("/health", "/link", "/artifacts/a1"):
                    async with http.get(server.make_url(path)) as r:
                        assert r.status == 403, path
                async with http.post(server.make_url("/enroll"), json={"code": "x"}) as r:
                    assert r.status == 403
        finally:
            await server.close()

    run(scenario())


def test_the_inbox_is_idempotent_and_survives_a_restart(tmp_path: Path) -> None:
    from ace_protocol import parse_envelope

    core = _core(tmp_path)
    envelope = parse_envelope(_error("s1", 1))
    run(core.inbox.dispatch(DEVICE, envelope))
    run(core.inbox.dispatch(DEVICE, envelope))
    again = _core(tmp_path)
    assert len(again.inbox.pending()) == 1


def test_the_core_binds_reusable_on_linux_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """18.10. live: with link connections open, a restart failed for ~60 s (TIME_WAIT). Linux binds with
    SO_REUSEADDR (a competing listener is still refused there); Windows keeps it off (port takeover)."""
    import sys

    from ace_core import serve as serve_module

    seen: dict = {}
    real = serve_module.web.TCPSite

    def spy(*args: object, **kwargs: object) -> object:
        seen.update(kwargs)
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(serve_module.web, "TCPSite", spy)
    core = _core(tmp_path)

    async def scenario() -> None:
        ready = asyncio.Event()
        task = asyncio.create_task(serve_module.serve(core, "127.0.0.1", 0, ready=ready))
        await asyncio.wait_for(ready.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert seen["reuse_address"] is sys.platform.startswith("linux")


def test_the_artifact_watch_is_built_without_telegram_too(tmp_path: Path) -> None:
    """plan-audit 1.69: the store is cleaned daily on every core; a warning waits until a bot can say it."""
    from ace_core.artifact_watch import ArtifactWatch

    core = _core(tmp_path)
    assert core.telegram is None and isinstance(core.artifact_watch, ArtifactWatch)
