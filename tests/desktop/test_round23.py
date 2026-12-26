"""Codex round 23 (operations, M7): backups that look fine but are not, checks that pass without knowing."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from ace_desktop import backup, doctor, health, vault_backup


def _db(path: Path, value: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS t (v TEXT)")
        conn.execute("DELETE FROM t")
        conn.execute("INSERT INTO t VALUES (?)", (value,))
        conn.commit()
    finally:
        conn.close()


def _at(hour: int) -> datetime:
    return datetime(2026, 12, 1, hour, tzinfo=UTC)


def test_a_zero_byte_database_never_replaces_a_good_snapshot(tmp_path: Path) -> None:  # 23.01
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "kernel.db", "x")
    good = backup.create(data, keep=1, now=lambda: _at(10))
    (data / "kernel.db").write_bytes(b"")  # a crash emptied it
    with pytest.raises(backup.BackupError, match="beschädigt"):
        backup.create(data, keep=1, now=lambda: _at(11))
    assert backup.snapshots(data) == [good]  # the good one was not pruned


def test_the_audit_anchor_travels_with_the_databases(tmp_path: Path) -> None:  # 23.02
    data = tmp_path / "data"
    data.mkdir()
    _db(data / "kernel.db", "alt")
    (data / "audit_head.json").write_text(json.dumps({"index": 1}), "utf-8")
    (data / "spend.json").write_text("{}", "utf-8")  # never: an older ledger counts too little
    snap = backup.create(data, now=lambda: _at(10))
    assert sorted(p.name for p in snap.iterdir()) == ["audit_head.json", "kernel.db"]
    _db(data / "kernel.db", "neu")
    (data / "audit_head.json").write_text(json.dumps({"index": 9}), "utf-8")
    kept = backup.restore(data, snap.name, now=lambda: _at(11))
    assert json.loads((data / "audit_head.json").read_text("utf-8")) == {"index": 1}
    assert json.loads((kept / "audit_head.json").read_text("utf-8")) == {"index": 9}  # nothing lost


@pytest.fixture
def brain(tmp_path: Path) -> Path:
    root = tmp_path / "Vault"
    (root / "AI Brain").mkdir(parents=True)
    (root / "AI Brain" / "index.md").write_text("Inhalt", "utf-8")
    return root


def test_a_backup_target_inside_the_vault_is_refused(brain: Path) -> None:  # 23.05
    with pytest.raises(vault_backup.VaultBackupError, match="im Vault"):
        vault_backup.create(brain, brain / "Sicherung", date(2026, 12, 1))
    assert not (brain / "Sicherung").exists()


def test_a_broken_zip_of_today_is_built_again(brain: Path, tmp_path: Path) -> None:  # 23.06
    dest = tmp_path / "backup"
    dest.mkdir()
    (dest / vault_backup.name_for(date(2026, 12, 1))).write_bytes(b"\0" * 64)  # NUL bytes after a crash
    path = vault_backup.create(brain, dest, date(2026, 12, 1))
    assert path is not None and vault_backup._readable(path, 1)


@pytest.mark.parametrize(
    ("stdout", "status"),
    [
        ('{"loggedIn": true}', doctor.OK),
        ('{"loggedIn": false}', doctor.BAD),
        ("kaputt", doctor.WARN),
        ("{}", doctor.WARN),
    ],
)
def test_an_unclear_login_is_not_ok(
    monkeypatch: pytest.MonkeyPatch, stdout: str, status: str
) -> None:  # 23.17
    monkeypatch.setattr(doctor, "claude_path", lambda: "claude")
    monkeypatch.setattr(health, "claude_path", lambda: "claude")
    real = health.claude_login
    monkeypatch.setattr(
        health, "claude_login", lambda **k: real(lambda *a, **kw: SimpleNamespace(stdout=stdout), **k)
    )
    assert [f.status for f in doctor.check_claude_login()] == [status]
    result = real(
        lambda *a, **kw: SimpleNamespace(stdout=stdout)
    )  # the voice announcer's default is unchanged
    assert (result is None) == (status != doctor.BAD)


def test_a_tool_that_starts_with_an_error_counts_as_missing(monkeypatch: pytest.MonkeyPatch) -> None:  # 23.16
    monkeypatch.setattr(doctor.shutil, "which", lambda exe: exe)
    monkeypatch.setattr(
        doctor, "_run", lambda args, *a, **k: subprocess.CompletedProcess(args, 1, "", "kaputt")
    )
    found = [f for f in doctor.check_tools() if "Python" not in f.text]
    assert found and all(f.status == t.when_missing for f, t in zip(found, doctor._TOOLS, strict=True))


def test_an_old_or_empty_backup_is_a_warning(tmp_path: Path) -> None:  # 23.14/23.15
    path = tmp_path / "core-1.age"
    path.write_bytes(b"x")
    now = datetime.now(UTC)
    assert doctor._fresh("Server", "S", path, "h", now).status == doctor.OK
    old = (now - timedelta(days=3)).timestamp()
    os.utime(path, (old, old))
    assert doctor._fresh("Server", "S", path, "h", now).status == doctor.WARN
    path.write_bytes(b"")
    assert doctor._fresh("Server", "S", path, "h").status == doctor.WARN


def test_enrolled_without_backup_key_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:  # 23.14
    from ace_desktop import core_backup, paths

    (tmp_path / "link.json").write_text("{}", "utf-8")
    monkeypatch.setattr(paths, "data_dir", lambda: tmp_path)
    monkeypatch.setattr(core_backup, "identity", lambda: None)
    assert [f.status for f in doctor.check_core_backup()] == [doctor.WARN]
    (tmp_path / "link.json").unlink()
    assert doctor.check_core_backup() == []  # not enrolled: nothing to say
