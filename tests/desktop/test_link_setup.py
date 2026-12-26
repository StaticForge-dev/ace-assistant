"""M5a enrollment end to end: `ace-core enroll` → `ace link join` → the link client connects."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import aiohttp
import pytest
from ace_core import cli as core_cli
from ace_core.link_server import LinkServer
from ace_desktop import link_setup
from ace_desktop.link_client import LinkClient
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.link import Outbox
from ace_kernel.sync import SessionLedger
from ace_protocol import Envelope
from aiohttp.test_utils import TestServer

PC = "node-pc"


def _server(db: Database, node: str | None = PC) -> LinkServer:
    async def whois(ip: str | None) -> str | None:
        return node

    async def dispatch(device: str, envelope: Envelope) -> None:
        pass

    return LinkServer(DeviceRegistry(db), SessionLedger(db), Outbox(db, "core"), whois, dispatch, poll_s=0.02)


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    stored: dict[str, str] = {}
    monkeypatch.setattr(link_setup.keys, "store", lambda name, value: stored.__setitem__(name, value))
    monkeypatch.setattr(link_setup, "data_dir", lambda: tmp_path)
    return stored


def test_core_cli_enrolls_and_revokes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "core.db"
    assert core_cli.main(["--db", str(db), "enroll", "desktop-noah", PC, "--raw-node"]) == 0
    combined = capsys.readouterr().out.splitlines()[1].strip()
    code, fingerprint = combined.rsplit(".", 1)  # the core's certificate pin rides along (tls.py)
    assert len(fingerprint) == 64 and (tmp_path / "tls" / "core.crt").exists()
    creds = DeviceRegistry(Database(db)).enroll(code, PC)
    assert creds.device_id == "desktop-noah"
    assert core_cli.main(["--db", str(db), "revoke-device", "desktop-noah"]) == 0
    assert not DeviceRegistry(Database(db)).authenticate("desktop-noah", creds.token, PC)
    assert core_cli.main(["--db", str(db), "revoke-device", "desktop-noah"]) == 1


def test_join_stores_the_token_in_the_vault_and_the_client_connects(
    vault: dict[str, str], tmp_path: Path
) -> None:
    core_db = Database()
    code = DeviceRegistry(core_db).issue_enrollment("desktop-noah", PC)

    async def scenario() -> None:
        server = TestServer(_server(core_db).app())
        await server.start_server()
        try:
            base = str(server.make_url("")).rstrip("/")
            async with aiohttp.ClientSession() as http:
                assert await link_setup.join(base, code, http=http, tailnet_only=False) == "desktop-noah"
                link = json.loads((tmp_path / "link.json").read_text("utf-8"))
                assert link == {"core_url": base, "device_id": "desktop-noah"}
                assert vault["ACE_DEVICE_TOKEN"] not in json.dumps(link)  # the token is never in a file
                client = LinkClient(
                    f"{base}/link",
                    "desktop-noah",
                    lambda: vault["ACE_DEVICE_TOKEN"],
                    Database(),
                    _noop,
                    poll_s=0.02,
                )
                task = asyncio.create_task(client.session(http))
                for _ in range(100):
                    if client.online:
                        break
                    await asyncio.sleep(0.02)
                assert client.online
                task.cancel()
                with pytest.raises((asyncio.CancelledError, Exception)):
                    await task
        finally:
            await server.close()

    asyncio.run(scenario())


def test_a_code_from_the_wrong_node_is_refused_and_nothing_is_stored(vault: dict[str, str]) -> None:
    core_db = Database()
    code = DeviceRegistry(core_db).issue_enrollment("desktop-noah", PC)

    async def scenario() -> None:
        server = TestServer(_server(core_db, node="node-fremd").app())
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                with pytest.raises(RuntimeError, match="anderen Gerät"):
                    await link_setup.join(str(server.make_url("")), code, http=http, tailnet_only=False)
        finally:
            await server.close()

    asyncio.run(scenario())
    assert vault == {}


async def _noop(envelope: Envelope) -> None:
    pass
