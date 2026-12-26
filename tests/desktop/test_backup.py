"""M7 runbook: Ace's databases are backed up consistently, kept 14 times and restored without loss."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_desktop.backup import BackupError, create, restore, snapshots


def _db(path: Path, value: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        conn.execute("DELETE FROM t")
        conn.execute("INSERT INTO t VALUES (?)", (value,))
        conn.commit()
    finally:
        conn.close()


def _value(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT v FROM t").fetchone()[0]
    finally:
        conn.close()


def test_backup_restore_round_trip(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "desktop.db", "alt")
    (data / ".env").write_text("SECRET=x", "utf-8")  # never backed up
    snap = create(data, now=lambda: datetime(2026, 10, 6, 12, 0, tzinfo=UTC))
    assert sorted(p.name for p in snap.iterdir()) == ["desktop.db"]
    _db(data / "desktop.db", "neu")
    kept = restore(data, snap.name, now=lambda: datetime(2026, 10, 6, 13, 0, tzinfo=UTC))
    assert _value(data / "desktop.db") == "alt" and _value(kept / "desktop.db") == "neu"  # nothing lost


def test_only_fourteen_are_kept_and_unknown_names_refused(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "kernel.db", "x")
    start = datetime(2026, 10, 1, tzinfo=UTC)
    for day in range(16):
        create(data, now=lambda d=day: start + timedelta(days=d))
    names = [p.name for p in snapshots(data)]
    assert len(names) == 14 and names[0] == "20261016-000000"
    with pytest.raises(BackupError, match="gibt es nicht"):
        restore(data, "../../etc")
    with pytest.raises(BackupError, match="Keine Datenbanken"):
        create(tmp_path / "leer")


def test_restore_refuses_while_a_database_is_open(tmp_path: Path) -> None:
    import sys

    data = tmp_path / "data"
    data.mkdir()
    _db(data / "desktop.db", "x")
    snap = create(data, now=lambda: datetime(2026, 10, 6, tzinfo=UTC))
    if sys.platform != "win32":
        pytest.skip("open files block renames only on Windows")
    holder = open(data / "desktop.db", "rb")  # noqa: SIM115 — Ace "running"
    try:
        with pytest.raises(BackupError, match="läuft noch"):
            restore(data, snap.name)
    finally:
        holder.close()


def test_damaged_or_empty_snapshots_never_touch_the_live_data(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "desktop.db", "live")
    snap = create(data, now=lambda: datetime(2026, 10, 6, tzinfo=UTC))
    (snap / "desktop.db").write_bytes(b"kaputt" * 100)
    with pytest.raises(BackupError, match="beschädigt"):
        restore(data, snap.name)
    assert _value(data / "desktop.db") == "live"
    (snap / "desktop.db").write_bytes(b"")  # truncated to zero bytes: SQLite would call it "ok"
    with pytest.raises(BackupError, match="beschädigt"):
        restore(data, snap.name)
    assert _value(data / "desktop.db") == "live"
    empty = data / "backups" / "20261007-000000"
    empty.mkdir()
    with pytest.raises(BackupError, match="leer"):
        restore(data, empty.name)
    assert _value(data / "desktop.db") == "live"


def test_side_files_never_stay_next_to_the_restored_database(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "desktop.db", "alt")
    snap = create(data, now=lambda: datetime(2026, 10, 6, tzinfo=UTC))
    _db(data / "desktop.db", "neu")
    (data / "desktop.db-journal").write_bytes(b"hot journal")  # an interrupted transaction
    (data / "kernel.db-wal").write_bytes(b"orphan")  # a side file without its database
    kept = restore(data, snap.name, now=lambda: datetime(2026, 10, 6, 1, tzinfo=UTC))
    assert not (data / "desktop.db-journal").exists() and not (data / "kernel.db-wal").exists()
    assert (kept / "desktop.db-journal").read_bytes() == b"hot journal"  # the live state keeps its journal
    assert _value(data / "desktop.db") == "alt"


def test_a_backup_holds_no_secret_anywhere_in_its_contents(tmp_path: Path) -> None:
    """plan-audit 4.12: keys live in the Credential Manager; the files that could hold one stay out."""
    secret = "gsk-not-a-real-key-4711"
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "desktop.db", "Noahs Notiz")
    _db(data / "evidence.db", secret)  # encrypted evidence: 90 days, then really gone — never backed up
    _db(data / "memory_vec.db", "abgeleiteter Index")
    for name in (".env", "hud_token"):
        (data / name).write_text(f"GROQ_API_KEY={secret}", "utf-8")
    snap = create(data, now=lambda: datetime(2026, 10, 28, 20, 0, tzinfo=UTC))
    assert sorted(p.name for p in snap.iterdir()) == ["desktop.db"]
    assert all(secret.encode() not in p.read_bytes() for p in snap.rglob("*") if p.is_file())
