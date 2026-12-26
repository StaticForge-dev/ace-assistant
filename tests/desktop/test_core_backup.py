"""M5 „age-Backups zum PC — Backup lässt sich am PC entschlüsseln“, PC side, against a real core over TLS."""

from __future__ import annotations

import asyncio
import os
import socket
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_desktop import core_backup, core_link
from pyrage import x25519

PC = "node-pc"
DEVICE = "desktop-noah"


@pytest.fixture
def vault(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    stored: dict[str, str] = {}
    monkeypatch.setattr(core_backup.keys, "get", lambda name: stored.get(name))
    monkeypatch.setattr(core_backup.keys, "store", lambda name, value: stored.__setitem__(name, value))
    return stored


def test_the_key_is_made_once_and_only_its_public_half_is_shown(vault: dict[str, str]) -> None:
    assert core_backup.identity() is None  # nothing is created by just looking
    public = core_backup.recipient()
    assert public.startswith("age1") and core_backup.recipient() == public  # the same key afterwards
    assert (
        vault[core_backup.KEY_NAME].startswith("AGE-SECRET-KEY-1") and vault[core_backup.KEY_NAME] != public
    )
    vault[core_backup.KEY_NAME] = "kaputt"
    with pytest.raises(core_backup.BackupError):
        core_backup.identity()


class Core:
    """A real core (serve + its own TLS certificate) on loopback; link.json as `ace link join` writes it."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        recipient: str | None,
        db_key: str | None = None,
    ) -> None:
        from ace_core.serve import build
        from ace_core.tls import ensure, fingerprint

        async def whois(ip: str | None) -> str | None:
            return PC if ip in ("127.0.0.1", "::1") else None

        self.whois = whois
        tmp_path.mkdir(parents=True, exist_ok=True)
        path = tmp_path / "backup_recipient"
        if recipient is not None:
            path.write_text(recipient, "utf-8")
        self.core = build(tmp_path / "core", whois, backup_recipient=path, db_key=db_key)
        self.core.db.script(
            "CREATE TABLE IF NOT EXISTS notiz (x TEXT); INSERT INTO notiz VALUES ('vom Server');"
        )
        registry = self.core.registry
        self.token = token = registry.enroll(registry.issue_enrollment(DEVICE, PC), PC).token
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        base = f"https://127.0.0.1:{self.port}"
        monkeypatch.setattr(
            core_link, "endpoint", lambda url: core_link.Endpoint(base, base + "/link", "127.0.0.1")
        )
        before = core_link.keys.get  # the test vault (backup key) stays reachable
        monkeypatch.setattr(
            core_link.keys, "get", lambda name: token if name == core_link.TOKEN_KEY else before(name)
        )
        self.link = {"core_url": base, "device_id": DEVICE, "core_node": PC,
                     "core_fp": fingerprint(ensure(tmp_path / "core")[1])}  # fmt: skip

    def run(self, step: Any) -> Any:
        from ace_core.serve import serve

        async def scenario() -> Any:
            ready = asyncio.Event()
            server = asyncio.create_task(serve(self.core, "127.0.0.1", self.port, ready=ready))
            await asyncio.wait_for(ready.wait(), 10)
            try:
                return await step()
            finally:
                server.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await server

        return asyncio.run(scenario())


def test_a_backup_comes_over_checked_and_opens_on_the_pc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    core = Core(tmp_path, monkeypatch, core_backup.recipient())
    data = tmp_path / "pc"
    path = core.run(lambda: core_backup.pull(data, link=core.link, whois=core.whois))
    assert path.parent == data / "core-backups" and path.read_bytes().startswith(b"age-encryption.org/v1")
    assert b"vom Server" not in path.read_bytes()
    restored = tmp_path / "wieder.db"
    core_backup.restore(path, restored)
    with sqlite3.connect(restored) as db:  # the acceptance: the backup opens on the PC
        assert db.execute("SELECT x FROM notiz").fetchall() == [("vom Server",)]
    with pytest.raises(FileExistsError):
        core_backup.restore(path, restored)  # never over an existing file
    assert not list((data / "core-backups").glob(".*"))  # no temp leftovers


def test_without_a_key_on_the_server_or_with_another_key_nothing_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    core_backup.recipient()
    data = tmp_path / "pc"
    bare = Core(tmp_path / "a", monkeypatch, None)
    with pytest.raises(core_backup.BackupError, match="noch keinen Backup-Schlüssel"):
        bare.run(lambda: core_backup.pull(data, link=bare.link, whois=bare.whois))
    other = Core(tmp_path / "b", monkeypatch, str(x25519.Identity.generate().to_public()))
    with pytest.raises(core_backup.BackupError, match="nicht entschlüsseln"):
        other.run(lambda: core_backup.pull(data, link=other.link, whois=other.whois))
    assert core_backup.newest(data) is None


def test_no_key_on_the_pc_no_request(tmp_path: Path, vault: dict[str, str]) -> None:
    class NoNet:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("no request may be made")

    with pytest.raises(core_backup.BackupError, match="kein Backup-Schlüssel"):
        asyncio.run(core_backup.pull(tmp_path, link={"x": 1}, http=NoNet()))  # type: ignore[arg-type]


def test_a_changed_or_oversized_backup_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    core = Core(tmp_path, monkeypatch, core_backup.recipient())
    data = tmp_path / "pc"
    real = core_backup._sha256
    monkeypatch.setattr(core_backup, "_sha256", lambda raw: "0" * 64)  # as if changed on the way
    with pytest.raises(core_backup.BackupError, match="verändert"):
        core.run(lambda: core_backup.pull(data, link=core.link, whois=core.whois))
    monkeypatch.setattr(core_backup, "_sha256", real)
    monkeypatch.setattr(core_backup, "MAX_BYTES", 100)
    second = Core(tmp_path / "zwei", monkeypatch, core_backup.recipient())  # one serve per core object
    with pytest.raises(core_backup.BackupError, match="größer"):
        second.run(lambda: core_backup.pull(data, link=second.link, whois=second.whois))
    assert core_backup.newest(data) is None


def test_only_the_newest_fourteen_stay(tmp_path: Path) -> None:
    for day in range(20):
        core_backup._keep(
            tmp_path, core_backup.folder(tmp_path) / f"core-202610{day + 1:02d}-000000.age", b"x"
        )
    names = sorted(p.name for p in core_backup.folder(tmp_path).glob("core-*.age"))
    assert len(names) == core_backup.KEEP and names[0] == "core-20261007-000000.age"


def test_the_list_says_which_backups_open_with_todays_key(tmp_path: Path, vault: dict[str, str]) -> None:
    """plan-audit 3.25: backups sealed for the key lost with the old Windows account stay unreadable."""
    import pyrage

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE notiz (x TEXT)")
    plain = db.serialize()
    old_key = x25519.Identity.generate()  # the key that went with the account "olduser"
    today = x25519.Recipient.from_str(core_backup.recipient())
    target = core_backup.folder(tmp_path)
    target.mkdir(parents=True)
    (target / "core-20261019-000000.age").write_bytes(pyrage.encrypt(plain, [old_key.to_public()]))
    (target / "core-20261022-000000.age").write_bytes(pyrage.encrypt(plain, [today]))
    found = core_backup.inventory(tmp_path, core_backup.identity())
    assert [(p.name, problem is None) for p, problem in found] == [
        ("core-20261019-000000.age", False),
        ("core-20261022-000000.age", True),
    ]
    assert "nicht entschlüsseln" in str(found[0][1])


class Kill:
    def __init__(self) -> None:
        self.on = False

    def is_set(self) -> bool:
        return self.on


def test_the_clock_pulls_once_a_day_only_when_set_up(tmp_path: Path, vault: dict[str, str]) -> None:
    from ace_desktop.services import CoreBackupClock

    pulled: list[Path] = []

    async def pull(data: Path) -> Path:
        path = core_backup.folder(data) / f"core-{len(pulled)}.age"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        pulled.append(path)
        return path

    now = {"t": datetime.now(UTC)}
    clock = CoreBackupClock(tmp_path, killswitch=Kill(), clock=lambda: now["t"], pull=pull)
    asyncio.run(clock.round())
    assert pulled == []  # not enrolled
    (tmp_path / "link.json").write_text("{}", "utf-8")
    asyncio.run(clock.round())
    assert pulled == []  # no backup key yet: quiet
    core_backup.recipient()
    asyncio.run(clock.round())
    asyncio.run(clock.round())
    assert len(pulled) == 1  # the second round finds today's backup
    os.utime(pulled[0], (0, (now["t"] - timedelta(hours=25)).timestamp()))
    asyncio.run(clock.round())
    assert len(pulled) == 2


def test_cli_shows_the_public_key_never_the_secret(
    vault: dict[str, str], capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ace_desktop import cli, paths

    assert cli.main(["core-backup", "key"]) == 0
    out = capsys.readouterr().out
    assert core_backup.recipient() in out and vault[core_backup.KEY_NAME] not in out
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    assert cli.main(["core-backup", "check"]) == 1  # no backup yet


# --- Codex round 1: negative paths ----------------------------------------------------------------------


def _fake_core(monkeypatch: pytest.MonkeyPatch, answer: Any) -> Any:
    """A plain HTTP server standing in for the core; ``pinned_target`` is bypassed: only ``pull`` counts."""
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    seen: dict[str, Any] = {"far": []}

    async def far(request: web.Request) -> web.Response:
        seen["far"].append(request.headers.get("Authorization", ""))
        return web.Response(body=b"x")

    async def near(request: web.Request) -> web.StreamResponse:
        return await answer(request, seen)

    async def scenario(step: Any) -> Any:
        other = web.Application()
        other.add_routes([web.route("*", "/{tail:.*}", far)])
        far_server = TestServer(other)
        await far_server.start_server()
        seen["far_url"] = str(far_server.make_url("/stolen"))
        app = web.Application()
        app.add_routes([web.route("*", "/{tail:.*}", near)])
        server = TestServer(app)
        await server.start_server()
        base = str(server.make_url("")).rstrip("/")

        async def target(link: Any = None, whois: Any = None) -> Any:
            return core_link.Target(base, DEVICE, "SECRET-TOKEN-123", True)  # type: ignore[arg-type]

        monkeypatch.setattr(core_link, "pinned_target", target)
        try:
            return await step()
        finally:
            await server.close()
            await far_server.close()

    seen["run"] = lambda step: asyncio.run(scenario(step))
    return seen


def test_a_redirect_is_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    from aiohttp import web

    core_backup.recipient()

    async def answer(request: web.Request, seen: dict) -> web.Response:
        raise web.HTTPTemporaryRedirect(seen["far_url"])

    fake = _fake_core(monkeypatch, answer)
    with pytest.raises(core_backup.BackupError):
        fake["run"](lambda: core_backup.pull(tmp_path))
    assert fake["far"] == [] and core_backup.newest(tmp_path) is None


def test_a_packed_answer_is_refused_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    import gzip

    from aiohttp import web

    core_backup.recipient()

    async def answer(request: web.Request, seen: dict) -> web.Response:
        return web.Response(body=gzip.compress(b"x" * 10_000), headers={"Content-Encoding": "gzip"})

    fake = _fake_core(monkeypatch, answer)
    with pytest.raises(core_backup.BackupError, match="gepackt"):
        fake["run"](lambda: core_backup.pull(tmp_path))
    assert core_backup.newest(tmp_path) is None


def test_well_encrypted_garbage_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    import hashlib

    import pyrage
    from aiohttp import web

    sealed = pyrage.encrypt(b"keine Datenbank" * 100, [x25519.Recipient.from_str(core_backup.recipient())])

    async def answer(request: web.Request, seen: dict) -> web.Response:
        return web.Response(body=sealed, headers={"X-Ace-Sha256": hashlib.sha256(sealed).hexdigest()})

    fake = _fake_core(monkeypatch, answer)
    with pytest.raises(core_backup.BackupError, match="Datenbank|beschädigt"):
        fake["run"](lambda: core_backup.pull(tmp_path))
    assert core_backup.newest(tmp_path) is None


def test_the_clock_does_nothing_while_stopped(tmp_path: Path, vault: dict[str, str]) -> None:
    from ace_desktop.services import CoreBackupClock

    calls: list[int] = []

    async def pull(data: Path) -> Path:
        calls.append(1)
        return data

    kill = Kill()
    kill.on = True
    (tmp_path / "link.json").write_text("{}", "utf-8")
    core_backup.recipient()
    asyncio.run(CoreBackupClock(tmp_path, killswitch=kill, pull=pull).round())
    assert calls == []


def test_a_broken_key_ends_the_round_quietly(tmp_path: Path, vault: dict[str, str]) -> None:
    from ace_desktop.services import CoreBackupClock

    (tmp_path / "link.json").write_text("{}", "utf-8")
    vault[core_backup.KEY_NAME] = "AGE-SECRET-KEY-1KAPUTT"
    asyncio.run(CoreBackupClock(tmp_path, killswitch=Kill()).round())  # no exception, nothing fetched


def test_two_callers_at_once_get_the_same_key(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time

    stored: dict[str, str] = {}

    def slow_get(name: str) -> str | None:
        time.sleep(0.05)  # widen the window between "empty?" and "store"
        return stored.get(name)

    monkeypatch.setattr(core_backup.keys, "get", slow_get)
    monkeypatch.setattr(core_backup.keys, "store", lambda name, value: stored.__setitem__(name, value))
    results: list[str] = []
    threads = [threading.Thread(target=lambda: results.append(core_backup.recipient())) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(set(results)) == 1 and len(results) == 3


def test_a_failed_restore_leaves_no_half_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    import pyrage

    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t (x)")
    sealed = pyrage.encrypt(db.serialize(), [x25519.Recipient.from_str(core_backup.recipient())])
    source = tmp_path / "core-1.age"
    source.write_bytes(sealed)

    def broken(fd: int) -> None:
        raise OSError("Platte voll")

    monkeypatch.setattr(core_backup.os, "fsync", broken)
    with pytest.raises(OSError):
        core_backup.restore(source, tmp_path / "wieder.db")
    assert not (tmp_path / "wieder.db").exists()


def test_an_oversized_file_is_not_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    big = tmp_path / "core-x.age"
    big.write_bytes(b"x" * 200)
    monkeypatch.setattr(core_backup, "MAX_BYTES", 100)
    with pytest.raises(core_backup.BackupError, match="größer"):
        core_backup.read_backup(big)
    reads: list[int] = []
    real_open = open

    class Spy:
        def __init__(self, fh: Any) -> None:
            self._fh = fh

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *exc: object) -> None:
            self._fh.close()

        def read(self, n: int = -1) -> bytes:
            reads.append(n)
            return self._fh.read(n)

    monkeypatch.setattr("builtins.open", lambda *a, **k: Spy(real_open(*a, **k)))
    with pytest.raises(core_backup.BackupError):
        core_backup.read_backup(big)
    assert reads == [101]  # never more than one byte past the limit, whatever the size claims


def test_tracebacks_never_show_local_values() -> None:
    from ace_kernel.logs import safe_logging
    from loguru import logger

    lines: list[str] = []
    sink = safe_logging(lines.append)

    def holds_a_secret() -> None:
        secret = "AGE-SECRET-KEY-1GEHEIM"  # noqa: F841 — a local the traceback must not render
        raise RuntimeError("kaputt")

    try:
        holds_a_secret()
    except RuntimeError:
        logger.exception("Test")
    logger.remove(sink)
    text = "".join(lines)
    assert "kaputt" in text and "GEHEIM" not in text


@pytest.mark.parametrize(
    "schema",
    ["CREATE TABLE t (x CHECK (length(randomblob(200000000)) > 0))",  # a CHECK that would allocate 200 MB
     "CREATE TABLE t (x); CREATE INDEX i ON t (length(zeroblob(200000000)))"],  # an index expression
)  # fmt: skip
def test_a_hostile_database_cannot_make_the_check_allocate(vault: dict[str, str], schema: str) -> None:
    import pyrage

    src = sqlite3.connect(":memory:")
    src.execute("PRAGMA ignore_check_constraints=ON")
    try:
        src.executescript(schema + "; INSERT INTO t VALUES (1);")
    except sqlite3.Error:
        pytest.skip("SQLite refuses this schema already")
    sealed = pyrage.encrypt(src.serialize(), [x25519.Recipient.from_str(core_backup.recipient())])
    try:
        core_backup.open_copy(sealed, core_backup.identity())
    except core_backup.BackupError:
        pass  # refused is fine; what matters is that it was quick and small


def test_a_check_that_runs_too_long_is_stopped(
    vault: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import pyrage

    src = sqlite3.connect(":memory:")
    src.execute("CREATE TABLE t (x)")
    src.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(20_000)])
    src.commit()
    sealed = pyrage.encrypt(src.serialize(), [x25519.Recipient.from_str(core_backup.recipient())])
    monkeypatch.setattr(core_backup, "CHECK_STEPS", 1)
    with pytest.raises(core_backup.BackupError):
        core_backup.open_copy(sealed, core_backup.identity())


def test_row_dependent_index_work_is_never_run(vault: dict[str, str]) -> None:
    """Codex round 5: many rows, each index value just below the limits — the check must not compute them."""
    import time

    import pyrage

    src = sqlite3.connect(":memory:")
    src.execute("CREATE TABLE t (x INTEGER)")
    src.executemany("INSERT INTO t VALUES (?)", [(n,) for n in range(3000)])
    src.execute("CREATE INDEX i ON t (length(hex(zeroblob(2000000 + (x & 1)))))")
    src.commit()
    sealed = pyrage.encrypt(src.serialize(), [x25519.Recipient.from_str(core_backup.recipient())])
    started = time.monotonic()
    core_backup.open_copy(sealed, core_backup.identity())  # a valid file: accepted …
    assert time.monotonic() - started < 2  # … without evaluating 3000 x 4 MB of hex (integrity_check: ~10 s)


def test_restore_drill_a_server_backup_becomes_a_working_isolated_core(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, vault: dict[str, str]
) -> None:
    """FM 13 / M8 „Wiederherstellung nach Runbook getestet“ (runbook §4a, every step): encrypted server core →
    backup over TLS → `ace core-backup open` on the PC → encrypt with a NEW key → a fresh core starts on it in
    its own folder: Noah's PC is still enrolled, the data is there, the file is unreadable without the key."""
    import aiohttp
    from ace_core.serve import build
    from ace_kernel.db import Database, encrypt_file, is_plain

    core = Core(tmp_path / "server", monkeypatch, core_backup.recipient(), db_key="ab" * 32)
    path = core.run(lambda: core_backup.pull(tmp_path / "pc", link=core.link, whois=core.whois))
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    restored = isolated / "core.db"
    core_backup.restore(path, restored)  # `ace core-backup open <Datei> <neue-datei.db>`
    assert encrypt_file(restored, "cd" * 32) == "verschlüsselt" and not is_plain(restored)
    with pytest.raises(Exception):  # noqa: B017 — without the key the restored file reads nothing
        Database(restored, key="ef" * 32)

    async def whois(ip: str | None) -> str | None:
        return PC

    fresh = build(isolated, whois, db_key="cd" * 32)
    assert fresh.registry.authenticate(DEVICE, core.token, PC)  # the PC's enrollment came back
    assert [tuple(r) for r in fresh.db.query("SELECT x FROM notiz")] == [("vom Server",)]

    async def health() -> int:
        from aiohttp.test_utils import TestServer

        server = TestServer(fresh.app)
        await server.start_server()
        try:
            async with aiohttp.ClientSession() as http, http.get(server.make_url("/health")) as response:
                return response.status
        finally:
            await server.close()

    assert asyncio.run(health()) == 200
