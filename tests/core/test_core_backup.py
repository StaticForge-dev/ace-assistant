"""M5 „age-Backups zum PC“, core side: only the enrolled device gets a copy, and only encrypted."""

from __future__ import annotations

import asyncio
import hashlib
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path

import aiohttp
import pyrage
import pytest
from ace_core import core_backup
from ace_core.core_backup import RECIPIENT, backup_routes, load_recipient
from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from aiohttp import web
from aiohttp.test_utils import TestServer
from pyrage import x25519

PC = "node-pc"
DEVICE = "desktop-noah"
SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "vps" / "setup.sh"


def test_a_snapshot_is_the_whole_database_in_bytes(tmp_path: Path) -> None:
    db = Database(tmp_path / "core.db")
    db.script("CREATE TABLE t (x TEXT); INSERT INTO t VALUES ('eins');")
    copy = sqlite3.connect(":memory:")
    copy.deserialize(db.snapshot())
    assert copy.execute("SELECT x FROM t").fetchall() == [("eins",)]


GOOD = str(x25519.Identity.generate().to_public())


@pytest.mark.parametrize(
    ("text", "ok"),
    [(GOOD, True), ("  " + GOOD + "\n", True),
     ("age1" + "q" * 58, False),  # the right letters, a wrong checksum (Codex)
     (GOOD[:-1] + ("q" if GOOD[-1] != "q" else "p"), False),
     ("age1" + "b" * 58, False),  # b is not bech32
     (GOOD[:-1], False), ("AGE-SECRET-KEY-1" + "Q" * 58, False), ("", False)],
)  # fmt: skip
def test_only_a_valid_public_key_counts(tmp_path: Path, text: str, ok: bool) -> None:
    (tmp_path / "r").write_text(text, "utf-8")
    assert (load_recipient(tmp_path / "r") is not None) is ok
    assert load_recipient(tmp_path / "fehlt") is None
    (tmp_path / "r").write_bytes(bytes([0xFF, 0xFE]) + b" kaputt")  # not UTF-8
    assert load_recipient(tmp_path / "r") is None


def test_setup_sh_accepts_the_same_keys_as_the_core() -> None:
    script = SCRIPT.read_text("utf-8")
    found = re.search(r'\[\[ "\$key" =~ \^(age1\[[^\]]+\]\{58\})\$ \]\]', script)
    assert found is not None and found.group(1) == RECIPIENT.pattern


def _core(tmp_path: Path, recipient: str | None) -> tuple[Callable[[], web.Application], Database, str]:
    db = Database(tmp_path / "core.db")
    registry = DeviceRegistry(db)
    token = registry.enroll(registry.issue_enrollment(DEVICE, PC), PC).token
    path = tmp_path / "backup_recipient"
    if recipient is not None:
        path.write_text(recipient + "\n", "utf-8")

    async def whois(ip: str | None) -> str | None:
        return PC

    def app() -> web.Application:  # a fresh app per event loop
        made = web.Application()
        made.add_routes(backup_routes(db, registry, whois, recipient_file=path))
        return made

    return app, db, token


def _get(app: Callable[[], web.Application], headers: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
    async def scenario() -> tuple[int, bytes, dict[str, str]]:
        server = TestServer(app())
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http:
                async with http.get(server.make_url("/backups/core"), headers=headers) as response:
                    return response.status, await response.read(), dict(response.headers)
        finally:
            await server.close()

    return asyncio.run(scenario())


def test_the_enrolled_pc_gets_an_encrypted_copy_only_it_can_read(tmp_path: Path) -> None:
    who = x25519.Identity.generate()
    app, db, token = _core(tmp_path, str(who.to_public()))
    db.script("CREATE TABLE notiz (x TEXT); INSERT INTO notiz VALUES ('nur-im-backup-lesbar');")
    status, body, headers = _get(app, {"X-Ace-Device": DEVICE, "Authorization": f"Bearer {token}"})
    assert status == 200 and body.startswith(b"age-encryption.org/v1")
    assert b"nur-im-backup-lesbar" not in body  # never in plaintext on the wire
    assert headers["X-Ace-Sha256"] == hashlib.sha256(body).hexdigest()
    copy = sqlite3.connect(":memory:")
    copy.deserialize(pyrage.decrypt(body, [who]))
    assert copy.execute("SELECT x FROM notiz").fetchall() == [("nur-im-backup-lesbar",)]
    with pytest.raises(Exception):  # noqa: B017 — pyrage.DecryptError: another key reads nothing
        pyrage.decrypt(body, [x25519.Identity.generate()])


def test_strangers_and_a_missing_key_get_nothing(tmp_path: Path) -> None:
    app, _, token = _core(tmp_path, str(x25519.Identity.generate().to_public()))
    assert _get(app, {"X-Ace-Device": DEVICE, "Authorization": "Bearer falsch"})[0] == 403
    assert _get(app, {})[0] == 403
    bare, _, token2 = _core(tmp_path / "ohne", None)
    assert _get(bare, {"X-Ace-Device": DEVICE, "Authorization": f"Bearer {token2}"})[0] == 404


def test_a_second_request_while_a_copy_is_made_is_turned_away(tmp_path: Path) -> None:
    app, _, token = _core(tmp_path, str(x25519.Identity.generate().to_public()))
    assert core_backup._IN_FLIGHT.acquire(blocking=False)
    try:
        status = _get(app, {"X-Ace-Device": DEVICE, "Authorization": f"Bearer {token}"})[0]
    finally:
        core_backup._IN_FLIGHT.release()
    assert status == 429


def test_a_database_beyond_the_budget_is_not_copied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _, token = _core(tmp_path, str(x25519.Identity.generate().to_public()))
    monkeypatch.setattr(core_backup, "MAX_DB", 1)
    assert _get(app, {"X-Ace-Device": DEVICE, "Authorization": f"Bearer {token}"})[0] == 507
    assert core_backup._IN_FLIGHT.acquire(blocking=False)  # the lock was given back
    core_backup._IN_FLIGHT.release()


def test_rows_still_in_the_wal_are_in_the_snapshot(tmp_path: Path) -> None:
    db = Database(tmp_path / "core.db")
    db.script("PRAGMA wal_autocheckpoint=0; CREATE TABLE t (x INTEGER);")
    with db.transaction() as conn:
        conn.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(500)])
    assert (tmp_path / "core.db-wal").stat().st_size > 0  # not checkpointed: the rows live in the WAL
    data = db.snapshot()
    assert data[18] == 1 and data[19] == 1  # opens as one file
    copy = sqlite3.connect(":memory:")
    copy.deserialize(data)
    assert copy.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 500
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_a_rollback_journal_database_is_copied_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "plain.db"
    with sqlite3.connect(path) as raw:
        raw.execute("PRAGMA journal_mode=DELETE")
        raw.execute("CREATE TABLE t (x TEXT)")
        raw.execute("INSERT INTO t VALUES ('a')")
    source = sqlite3.connect(path)
    db = Database.__new__(Database)  # the same snapshot code on a non-WAL connection
    import threading

    db._conn, db._lock, db.encrypted = source, threading.RLock(), False  # noqa: SLF001
    data = db.snapshot()
    assert data[18] == 1 and data[19] == 1
    copy = sqlite3.connect(":memory:")
    copy.deserialize(data)
    assert copy.execute("SELECT x FROM t").fetchall() == [("a",)]


def test_the_slot_is_freed_only_when_the_copy_is_done() -> None:
    async def scenario() -> list[bool]:
        assert core_backup._IN_FLIGHT.acquire(blocking=False)
        gate = asyncio.Event()

        async def copying() -> bytes:
            await gate.wait()
            return b"x"

        work = asyncio.ensure_future(copying())
        core_backup._free_when_done(work)  # the client hung up while the copy still runs
        seen = [core_backup._IN_FLIGHT.locked()]
        gate.set()
        await work
        await asyncio.sleep(0)
        seen.append(core_backup._IN_FLIGHT.locked())
        return seen

    assert asyncio.run(scenario()) == [True, False]


def test_the_size_budget_stops_the_copy_early(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "core.db")
    db.script("CREATE TABLE t (x BLOB);")
    with db.transaction() as conn:
        conn.executemany("INSERT INTO t VALUES (?)", [(b"x" * 4000,) for _ in range(2000)])  # ~8 MB
    steps: list[int] = []
    real = db._conn  # noqa: SLF001 — watch the steps of the real copy

    class Watched:
        def execute(self, *args: object) -> object:
            return real.execute(*args)

        def backup(self, target: object, *, pages: int = -1, progress: object = None) -> None:
            def seen(status: int, remaining: int, total: int) -> None:
                steps.append(total - remaining)
                progress(status, remaining, total)  # type: ignore[operator]

            real.backup(target, pages=pages, progress=seen)  # type: ignore[arg-type]

    db._conn = Watched()  # type: ignore[assignment]  # noqa: SLF001
    with pytest.raises(ValueError):
        db.snapshot(max_bytes=100_000)
    assert steps and steps[-1] <= 256  # stopped after the first small step, not after copying 8 MB
    db._conn = real  # noqa: SLF001
    assert len(db.snapshot(max_bytes=10**8)) > 8_000_000


def test_what_the_core_may_send_the_pc_accepts() -> None:
    from ace_desktop import core_backup as pc

    # age adds a header (~200 bytes) and 16 bytes per 64 KiB chunk: well inside the gap
    assert core_backup.MAX_DB * 1.01 + 4096 < pc.MAX_BYTES
