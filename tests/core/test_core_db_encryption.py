"""M5d / PLAN §12 „Verschlüsselung at rest“: core.db is SQLCipher-encrypted on the VPS. The key comes only
from systemd (``core_db_key``); backups to the PC stay plain SQLite inside age; plain files convert once."""

from __future__ import annotations

import os
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from ace_core import cli
from ace_core.serve import build
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database, DatabaseKeyError, encrypt_file, is_plain

KEY = secrets.token_hex(32)
SECRET = "geheim-Termin-4711"


def _plain_rows(data: bytes, sql: str) -> list[tuple]:
    copy = sqlite3.connect(":memory:")
    copy.deserialize(data)
    return [tuple(r) for r in copy.execute(sql)]


def test_the_file_on_disk_never_shows_content(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    db = Database(path, key=KEY)
    db.script(f"CREATE TABLE t (x TEXT); INSERT INTO t VALUES ('{SECRET}');")
    db.close()
    raw = path.read_bytes()
    assert not raw.startswith(b"SQLite format 3") and SECRET.encode() not in raw
    again = Database(path, key=KEY)
    assert [r[0] for r in again.query("SELECT x FROM t")] == [SECRET]
    again.close()


def test_a_wrong_key_or_no_key_never_opens_it(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    Database(path, key=KEY).close()
    with pytest.raises(DatabaseKeyError):
        Database(path, key=secrets.token_hex(32))
    with pytest.raises(DatabaseKeyError):  # a plain open would create tables next to garbage — refused
        Database(path)


def test_a_key_on_a_plain_file_is_refused_instead_of_reading_it_plain(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    Database(path).close()
    with pytest.raises(DatabaseKeyError, match="nicht verschlüsselt"):
        Database(path, key=KEY)


@pytest.mark.parametrize("bad", ["", "abc", "x" * 64, KEY.upper(), KEY + "0", "' OR 1; --" + KEY[:54]])
def test_only_64_lowercase_hex_digits_reach_the_pragma(tmp_path: Path, bad: str) -> None:
    with pytest.raises(ValueError):
        Database(tmp_path / "core.db", key=bad)


def _fill(db: Database) -> None:
    db.script(
        """
        CREATE TABLE q (id TEXT, body TEXT);
        CREATE TABLE auto (id INTEGER PRIMARY KEY AUTOINCREMENT, v BLOB);
        CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT) WITHOUT ROWID;
        CREATE TABLE gen (a INTEGER, b INTEGER GENERATED ALWAYS AS (a * 2) VIRTUAL);
        CREATE TABLE log (n INTEGER);
        CREATE TRIGGER q_log AFTER INSERT ON q BEGIN INSERT INTO log VALUES (1); END;
        CREATE INDEX q_body ON q (body);
        """
    )
    with db.transaction() as conn:
        for i in range(5):
            conn.execute("INSERT INTO q VALUES (?, ?)", (f"id{i}", f"ä€🙂 {i}"))
        conn.execute("DELETE FROM q WHERE id IN ('id1', 'id3')")  # gaps: rowids must stay as they are
        conn.execute("INSERT INTO auto (v) VALUES (x'00ff10')")
        conn.execute("INSERT INTO auto (v) VALUES (NULL)")
        conn.execute("DELETE FROM auto WHERE id = 2")  # the AUTOINCREMENT counter stays at 2
        conn.execute("INSERT INTO kv VALUES ('b', 'zwei'), ('a', 'eins')")
        conn.execute("INSERT INTO gen (a) VALUES (21)")
    db.script("PRAGMA user_version = 9")


def test_the_backup_copy_of_an_encrypted_db_is_a_faithful_plain_db(tmp_path: Path) -> None:
    db = Database(tmp_path / "core.db", key=KEY)
    _fill(db)
    data = db.snapshot()
    assert data.startswith(b"SQLite format 3\x00") and data[18] == 1 and data[19] == 1
    assert _plain_rows(data, "SELECT rowid, id, body FROM q ORDER BY rowid") == [
        (1, "id0", "ä€🙂 0"), (3, "id2", "ä€🙂 2"), (5, "id4", "ä€🙂 4")]  # fmt: skip
    assert _plain_rows(data, "SELECT id, v FROM auto") == [(1, b"\x00\xff\x10")]
    assert _plain_rows(data, "SELECT seq FROM sqlite_sequence WHERE name = 'auto'") == [(2,)]
    assert _plain_rows(data, "SELECT k, v FROM kv") == [("a", "eins"), ("b", "zwei")]
    assert _plain_rows(data, "SELECT a, b FROM gen") == [(21, 42)]
    assert _plain_rows(data, "SELECT count(*) FROM log") == [(5,)]  # no trigger fired during the copy
    assert _plain_rows(data, "PRAGMA user_version") == [(9,)]
    names = _plain_rows(
        data, "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY 2"
    )
    assert ("index", "q_body") in names and ("trigger", "q_log") in names
    assert _plain_rows(data, "PRAGMA integrity_check") == [("ok",)]


def test_the_encrypted_backup_copy_respects_the_size_limit(tmp_path: Path) -> None:
    db = Database(tmp_path / "core.db", key=KEY)
    db.script("CREATE TABLE big (x BLOB)")
    with db.transaction() as conn:
        conn.executemany("INSERT INTO big VALUES (?)", [(os.urandom(4000),) for _ in range(300)])
    with pytest.raises(ValueError):
        db.snapshot(max_bytes=200_000)
    assert len(db.snapshot(max_bytes=10**8)) > 1_000_000


def test_the_whole_core_schema_survives_the_backup_copy(tmp_path: Path) -> None:
    core = build(tmp_path, whois=None, db_key=KEY)  # type: ignore[arg-type]  # no request is served
    Calendar(core.db).add_reminder(f"Erinnerung {SECRET}", datetime(2026, 10, 20, 13, tzinfo=UTC))
    core.registry.issue_enrollment("desktop-noah", "node-pc")
    data = core.db.snapshot()
    tables = [r[0] for r in core.db.query("SELECT name FROM sqlite_master WHERE type='table'")]
    assert len(tables) > 5
    for table in tables:
        mine = (
            [tuple(r) for r in core.db.query(f'SELECT * FROM "{table}" ORDER BY rowid')]
            if not table.startswith("sqlite_")
            else None
        )
        if mine is not None:
            assert _plain_rows(data, f'SELECT * FROM "{table}" ORDER BY rowid') == mine, table
    assert SECRET.encode() not in (tmp_path / "core.db").read_bytes()
    core.db.close()


def _plain_with_wal(path: Path) -> None:
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA journal_mode=WAL")
    raw.execute("PRAGMA wal_autocheckpoint=0")  # the rows stay in the -wal file
    raw.execute("CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, x TEXT)")
    raw.executemany("INSERT INTO t (x) VALUES (?)", [(SECRET,), ("zwei",)])
    raw.execute("PRAGMA user_version = 4")
    raw.commit()
    raw.close()


def test_a_plain_file_is_converted_once_with_everything_in_it(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    _plain_with_wal(path)
    assert encrypt_file(path, KEY) == "verschlüsselt"
    assert not is_plain(path) and SECRET.encode() not in path.read_bytes()
    assert not Path(f"{path}-wal").exists() and not (tmp_path / "core.db.enc-tmp").exists()
    db = Database(path, key=KEY)
    assert [tuple(r) for r in db.query("SELECT id, x FROM t")] == [(1, SECRET), (2, "zwei")]
    assert db.query("PRAGMA user_version")[0][0] == 4
    db.close()
    assert encrypt_file(path, KEY) == "schon verschlüsselt"
    with pytest.raises(DatabaseKeyError):
        encrypt_file(path, secrets.token_hex(32))
    assert encrypt_file(tmp_path / "fehlt.db", KEY) == "neu"


def test_a_failed_check_leaves_the_old_file_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "core.db"
    _plain_with_wal(path)
    import ace_kernel.db as dbmod

    real = dbmod._copy_database  # noqa: SLF001

    def tampering(src: object, dst: Any, check: object) -> None:
        real(src, dst, check)
        dst.execute("UPDATE t SET x = 'anders' WHERE id = 2")  # same row count, other content

    monkeypatch.setattr(dbmod, "_copy_database", tampering)
    with pytest.raises(RuntimeError):
        encrypt_file(path, KEY)
    assert is_plain(path) and not (tmp_path / "core.db.enc-tmp").exists()
    raw = sqlite3.connect(path)
    assert raw.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    raw.close()


def _gappy(path: Path) -> None:
    """Rowid gaps in a table without INTEGER PRIMARY KEY, and a table whose column is CALLED rowid."""
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE q (body TEXT)")
    raw.executemany("INSERT INTO q VALUES (?)", [(f"m{i}",) for i in range(6)])
    raw.execute("DELETE FROM q WHERE body IN ('m0', 'm2', 'm3')")  # hidden rowids now 2, 5, 6
    raw.execute("CREATE TABLE odd (rowid TEXT, v TEXT)")  # the name rowid is taken: _rowid_ still works
    raw.executemany("INSERT INTO odd VALUES (?, ?)", [("a", "1"), ("b", "2"), ("c", "3")])
    raw.execute("DELETE FROM odd WHERE v = '1'")
    raw.commit()
    raw.close()


GAPS_Q = [(2, "m1"), (5, "m4"), (6, "m5")]
GAPS_ODD = [(2, "b", "2"), (3, "c", "3")]


def test_the_conversion_keeps_hidden_rowids(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    _gappy(path)
    assert encrypt_file(path, KEY) == "verschlüsselt"
    db = Database(path, key=KEY)
    assert [tuple(r) for r in db.query("SELECT rowid, body FROM q ORDER BY rowid")] == GAPS_Q
    assert [tuple(r) for r in db.query("SELECT _rowid_, rowid, v FROM odd ORDER BY _rowid_")] == GAPS_ODD
    # and the backup copy of the encrypted file keeps them too
    data = db.snapshot()
    db.close()
    assert _plain_rows(data, "SELECT rowid, body FROM q ORDER BY rowid") == GAPS_Q
    assert _plain_rows(data, "SELECT _rowid_, rowid, v FROM odd ORDER BY _rowid_") == GAPS_ODD


CRASH = """
import os, sqlite3, sys
raw = sqlite3.connect(sys.argv[1], isolation_level=None)
raw.execute("PRAGMA journal_mode=WAL")
raw.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, x TEXT)")
raw.execute("PRAGMA wal_checkpoint(TRUNCATE)")
raw.execute("PRAGMA wal_autocheckpoint=0")
raw.execute("INSERT INTO t (x) VALUES ('nur in der WAL')")
raw.execute("UPDATE t SET x = 'geändert in der WAL' WHERE id = 1")
os._exit(0)  # no close: the committed rows exist only in core.db-wal (as after a crash or power loss)
"""


def test_rows_only_in_an_orphaned_wal_are_converted_too(tmp_path: Path) -> None:
    import subprocess
    import sys

    path = tmp_path / "core.db"
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, x TEXT)")
    raw.execute("INSERT INTO t (x) VALUES ('alt')")
    raw.commit()
    raw.close()
    subprocess.run([sys.executable, "-c", CRASH, str(path)], check=True)
    wal = Path(f"{path}-wal")
    assert wal.exists() and wal.stat().st_size > 0
    assert b"nur in der WAL" not in path.read_bytes()  # not yet in the main file
    assert encrypt_file(path, KEY) == "verschlüsselt"
    assert not wal.exists()
    db = Database(path, key=KEY)
    assert [tuple(r) for r in db.query("SELECT id, x FROM t ORDER BY id")] == [
        (1, "geändert in der WAL"), (2, "nur in der WAL")]  # fmt: skip
    db.close()


def test_a_leftover_from_an_interrupted_conversion_is_cleaned_up(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    _plain_with_wal(path)
    (tmp_path / "core.db.enc-tmp").write_bytes(b"halb geschrieben")
    (tmp_path / "core.db.enc-tmp-journal").write_bytes(b"x")
    assert encrypt_file(path, KEY) == "verschlüsselt"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["core.db"]


def test_backup_copies_sort_in_memory_only(tmp_path: Path) -> None:
    db = Database(tmp_path / "core.db", key=KEY)
    assert db.query("PRAGMA temp_store")[0][0] in (2, "2")  # the encrypted connection itself, too
    db.close()


def test_a_database_still_in_use_is_not_converted(tmp_path: Path) -> None:
    path = tmp_path / "core.db"
    _plain_with_wal(path)
    reader = sqlite3.connect(path, isolation_level=None)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM t").fetchone()  # an open read pins the WAL: no full checkpoint
    try:
        with pytest.raises(RuntimeError, match="noch geöffnet"):
            encrypt_file(path, KEY)
    finally:
        reader.execute("COMMIT")
        reader.close()
    assert is_plain(path) and not (tmp_path / "core.db.enc-tmp").exists()
    assert encrypt_file(path, KEY) == "verschlüsselt"  # once nobody holds it, it works


def _creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str | None) -> None:
    folder = tmp_path / "creds"
    folder.mkdir()
    if key is not None:
        (folder / "core_db_key").write_text(key + "\n", "utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(folder))


def test_encrypted_mode_without_the_systemd_key_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    db = tmp_path / "core.db"
    assert cli.main(["--db", str(db), "--encrypted", "revoke-device", "x"]) == 2
    assert cli.main(["--db", str(db), "--encrypted", "db", "encrypt"]) == 2
    assert not db.exists()  # nothing was created plain
    assert "Schlüssel" in capsys.readouterr().err


def test_the_cli_converts_and_then_works_on_the_encrypted_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "core.db"
    Database(db).close()  # an old plain core.db, as on the server before M5d
    _creds(tmp_path, monkeypatch, KEY)
    assert cli.main(["--db", str(db), "--encrypted", "db", "encrypt"]) == 0
    assert "core.db: verschlüsselt" in capsys.readouterr().out
    assert cli.main(["--db", str(db), "--encrypted", "enroll", "desktop-noah", "node-pc", "--raw-node"]) == 0
    assert not is_plain(db)
    # without the key the commands refuse with a clear message instead of a traceback
    assert cli.main(["--db", str(db), "revoke-device", "desktop-noah"]) == 2
    assert "verschlüsselt" in capsys.readouterr().err
    assert cli.main(["--db", str(db), "--encrypted", "revoke-device", "desktop-noah"]) == 1  # only a code
    assert "nicht angemeldet" in capsys.readouterr().out
