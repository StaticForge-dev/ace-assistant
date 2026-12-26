"""M5d: the core signs Policy-Epochs, the PC's gate takes them — and nothing else does (PLAN §13)."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import aiohttp
import pytest
from ace_core.epochs import EPOCH_TOOL, EpochSender, public_hex, signing_key
from ace_core.link_server import LinkServer
from ace_desktop import core_link, link_setup
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from ace_kernel.epoch import EpochGate, policy_hash
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox, make_envelope
from ace_kernel.sync import SessionLedger
from ace_protocol import Envelope, dump_json, parse_envelope
from aiohttp.test_utils import TestServer

PC = "node-pc"
NOW = datetime(2026, 10, 18, 12, 0, tzinfo=UTC)


def _policy(tmp_path: Path) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text("rules: []\n", "utf-8")
    return path


def _sender(tmp_path: Path, kill: KillSwitch | None = None) -> tuple[EpochSender, Database, Outbox, bytes]:
    db = Database()
    registry = DeviceRegistry(db)
    registry.enroll(registry.issue_enrollment("desktop-noah", PC), PC)
    outbox = Outbox(db, "core")
    key = signing_key(tmp_path)
    sender = EpochSender(db, outbox, key, _policy(tmp_path), kill or KillSwitch(), clock=lambda: NOW)
    return sender, db, outbox, key


def _waiting(db: Database) -> list[dict]:
    rows = db.query("SELECT recipient, kind, payload FROM outbox ORDER BY rowid")
    return [{"to": r["recipient"], "kind": r["kind"], **json.loads(r["payload"])} for r in rows]


def test_the_signing_key_is_made_once_and_kept(tmp_path: Path) -> None:
    first = signing_key(tmp_path)
    assert len(first) == 32 and signing_key(tmp_path) == first
    assert len(public_hex(first)) == 64
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "epoch_signing.key").write_bytes(b"short")
    (tmp_path / "broken" / "epoch_signing.key").chmod(0o600)  # only the length is wrong (Codex round 2)
    with pytest.raises(ValueError):
        signing_key(tmp_path / "broken")


def test_each_device_waits_for_exactly_the_newest_epoch(tmp_path: Path) -> None:
    sender, db, _, key = _sender(tmp_path)
    assert sender.tick() == 1 and sender.tick() == 2
    waiting = _waiting(db)
    assert len(waiting) == 1  # the stale one was dropped: a PC that was off gets ONE statement
    command = waiting[0]
    assert command["to"] == "desktop-noah" and command["kind"] == "command" and command["tool"] == EPOCH_TOOL
    assert command["args"]["epoch"] == 2 and command["args"]["stopped"] is False
    gate = EpochGate(public_key=bytes.fromhex(public_hex(key)), own_policy=policy_hash(_policy(tmp_path)),
                     clock=lambda: NOW)  # fmt: skip
    assert gate.blocks(live=False, actor="system", mutating=True) is not None
    assert gate.accept(command["args"])
    assert gate.blocks(live=False, actor="system", mutating=True) is None


def test_other_messages_stay_and_numbers_survive_a_restart(tmp_path: Path) -> None:
    sender, db, outbox, key = _sender(tmp_path)
    outbox.put("desktop-noah", "error", {"code": "X", "message_de": "x", "retryable": False})
    sender.tick()
    again = EpochSender(db, outbox, key, _policy(tmp_path), KillSwitch(), clock=lambda: NOW)
    assert again.tick() == 2  # the counter is in the core's database, it never starts over
    assert [w["kind"] for w in _waiting(db)] == ["error", "command"]


def test_a_stop_on_the_core_travels_in_the_statement(tmp_path: Path) -> None:
    kill = KillSwitch()
    sender, db, _, _ = _sender(tmp_path, kill)
    kill.trigger("Not-Aus")
    sender.tick()
    assert _waiting(db)[0]["args"]["stopped"] is True


def test_no_device_no_epoch(tmp_path: Path) -> None:
    db = Database()
    DeviceRegistry(db)  # the core always has its registry before the sender (serve.build)
    sender = EpochSender(db, Outbox(db, "core"), signing_key(tmp_path), _policy(tmp_path), KillSwitch())
    assert sender.tick() == 0 and _waiting(db) == []


def test_run_ticks_until_stopped(tmp_path: Path) -> None:
    sender, db, _, _ = _sender(tmp_path)
    sender._every = 0.01  # noqa: SLF001

    async def scenario() -> None:
        task = asyncio.create_task(sender.run())
        for _ in range(200):
            if _waiting(db) and _waiting(db)[0]["args"]["epoch"] >= 3:
                break
            await asyncio.sleep(0.01)
        sender.stop()
        await asyncio.wait_for(task, 2)

    asyncio.run(scenario())
    assert _waiting(db)[0]["args"]["epoch"] >= 3


def _command(args: dict, tool: str = EPOCH_TOOL) -> Envelope:
    payload = {"id": "c1", "tool": tool, "args": args, "target": "desktop", "job_id": None,
               "idempotency_key": "k1",
               "provenance": [{"source": "system", "ref": "core", "ts": "2026-10-18T12:00:00.000Z"}],
               }  # fmt: skip
    raw = make_envelope(kind="command", payload=payload, sender="core", recipient="desktop-noah",
                        session_id="s1", seq=1)  # fmt: skip
    return parse_envelope(dump_json(raw))


class _Gate:
    def __init__(self, answer: bool) -> None:
        self.answer = answer
        self.seen: list[dict] = []

    def accept(self, signed: dict) -> bool:
        self.seen.append(signed)
        return self.answer


@pytest.mark.parametrize("answer", [True, False])
def test_the_pc_hands_an_epoch_to_the_gate_and_never_stores_it(tmp_path: Path, answer: bool) -> None:
    gate = _Gate(answer)
    inbox = core_link.DesktopInbox(Database(tmp_path / "pc.db"), gate=gate)
    asyncio.run(inbox.dispatch(_command({"epoch": 7})))
    assert gate.seen == [{"epoch": 7}] and inbox.pending() == []  # never a task, never a tool run
    asyncio.run(inbox.dispatch(_command({"x": 1}, tool="shop.orders")))
    assert gate.seen == [{"epoch": 7}] and [r["kind"] for r in inbox.pending()] == ["command"]


def test_without_a_gate_an_epoch_is_dropped(tmp_path: Path) -> None:
    inbox = core_link.DesktopInbox(Database(tmp_path / "pc.db"))
    asyncio.run(inbox.dispatch(_command({"epoch": 7})))
    assert inbox.pending() == []


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    stored: dict[str, str] = {}
    monkeypatch.setattr(link_setup.keys, "store", lambda name, value: stored.__setitem__(name, value))
    monkeypatch.setattr(link_setup, "data_dir", lambda: tmp_path)
    return stored


@pytest.mark.parametrize(("offered", "kept"), [("ab" * 32, True), ("AB" * 32, False), ("kaputt", False)])
def test_join_keeps_only_a_well_formed_public_key(
    vault: dict[str, str], tmp_path: Path, offered: str, kept: bool
) -> None:
    core_db = Database()
    code = DeviceRegistry(core_db).issue_enrollment("desktop-noah", PC)

    async def whois(ip: str | None) -> str | None:
        return PC

    async def dispatch(device: str, envelope: Envelope) -> None:
        pass

    server_app = LinkServer(DeviceRegistry(core_db), SessionLedger(core_db), Outbox(core_db, "core"), whois,
                            dispatch, poll_s=0.02, signing_public=offered).app()  # fmt: skip

    async def scenario() -> None:
        server = TestServer(server_app)
        await server.start_server()
        try:
            base = str(server.make_url("")).rstrip("/")
            async with aiohttp.ClientSession() as http:
                assert await link_setup.join(base, code, http=http, tailnet_only=False) == "desktop-noah"
        finally:
            await server.close()

    asyncio.run(scenario())
    link = json.loads((tmp_path / "link.json").read_text("utf-8"))
    assert ("core_signing_key" in link) is kept
    if kept:
        assert link["core_signing_key"] == offered


def test_the_core_builds_its_sender_and_key(tmp_path: Path) -> None:
    from ace_core.serve import POLICY, build

    async def whois(ip: str | None) -> str | None:
        return None

    core = build(tmp_path / "core", whois, killswitch=KillSwitch())
    assert core.epochs is not None and (tmp_path / "core" / "epoch_signing.key").exists()
    assert POLICY.name == "policy.yaml" and POLICY.exists()  # the checkout's own policy is what gets signed


def test_a_half_written_or_foreign_key_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "epoch_signing.key").write_bytes(b"")  # a crash mid-write in the old scheme
    (tmp_path / "epoch_signing.key").chmod(0o600)
    with pytest.raises(ValueError):
        signing_key(tmp_path)
    assert not list(tmp_path.glob(".epoch_signing.key.*"))  # no temp file left behind


@pytest.mark.skipif(os.name != "posix", reason="Linux rights — the core runs on Linux")
def test_on_linux_the_key_must_be_0600_and_no_symlink(tmp_path: Path) -> None:
    key = signing_key(tmp_path / "a")
    assert stat.S_IMODE((tmp_path / "a" / "epoch_signing.key").stat().st_mode) == 0o600
    (tmp_path / "a" / "epoch_signing.key").chmod(0o644)
    with pytest.raises(PermissionError):
        signing_key(tmp_path / "a")
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "epoch_signing.key").symlink_to(tmp_path / "a" / "epoch_signing.key")
    with pytest.raises(PermissionError):
        signing_key(tmp_path / "b")
    (tmp_path / "c").mkdir()
    os.mkfifo(tmp_path / "c" / "epoch_signing.key", 0o600)  # type: ignore[attr-defined]
    with pytest.raises(PermissionError):  # refused at once, no hanging start
        signing_key(tmp_path / "c")
    assert len(key) == 32


def test_the_counter_lives_on_disk(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    db = Database(path)
    registry = DeviceRegistry(db)
    registry.enroll(registry.issue_enrollment("desktop-noah", PC), PC)
    key = signing_key(tmp_path)
    assert EpochSender(db, Outbox(db, "core"), key, _policy(tmp_path), KillSwitch()).tick() == 1
    reopened = Database(path)
    assert EpochSender(reopened, Outbox(reopened, "core"), key, _policy(tmp_path), KillSwitch()).tick() == 2


def test_an_epoch_already_on_the_wire_stays_until_acknowledged(tmp_path: Path) -> None:
    sender, db, outbox, _ = _sender(tmp_path)
    sender.tick()
    sent = outbox.next_batch("desktop-noah", "s1", 1)  # sent in session s1, not yet acknowledged
    assert [e.payload.args["epoch"] for e in sent] == [1]
    sender.tick()
    sender.tick()
    assert [w["args"]["epoch"] for w in _waiting(db)] == [1, 3]  # the in-flight one + only the newest unsent
    assert outbox.acknowledged("desktop-noah", "s1", 1) == 1
    assert [w["args"]["epoch"] for w in _waiting(db)] == [3]


def test_forged_and_replayed_statements_open_nothing(tmp_path: Path) -> None:
    sender, db, _, key = _sender(tmp_path)
    sender.tick()
    good = _waiting(db)[0]["args"]
    gate = EpochGate(public_key=bytes.fromhex(public_hex(key)), own_policy=policy_hash(_policy(tmp_path)),
                     clock=lambda: NOW)  # fmt: skip
    inbox = core_link.DesktopInbox(Database(tmp_path / "pc.db"), gate=gate)
    forged = {**good, "stopped": False, "epoch": 99}  # changed after signing
    for statement in (forged, {"epoch": 5}, "kaputt"):
        asyncio.run(inbox.dispatch(_command(statement if isinstance(statement, dict) else {"x": statement})))
    assert gate.blocks(live=False, actor="system", mutating=True) is not None and inbox.pending() == []
    asyncio.run(inbox.dispatch(_command(good)))
    assert gate.blocks(live=False, actor="system", mutating=True) is None
    sender.tick()
    newer = _waiting(db)[-1]["args"]
    asyncio.run(inbox.dispatch(_command(newer)))
    assert not gate.accept(good)  # a replay of the older one is refused
    assert inbox.pending() == []
