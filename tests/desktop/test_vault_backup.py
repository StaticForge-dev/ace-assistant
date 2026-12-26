"""M10: the Brain's daily ZIP — complete, checked, once a day, newest 14, no links followed."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from ace_desktop import vault_backup
from ace_desktop.services import VaultBackupClock


@pytest.fixture
def brain(tmp_path: Path) -> Path:
    root = tmp_path / "Vault"
    for rel in ("00 Start.md", "AI Brain/wiki/index.md", "04 Trading/Regeln.md", ".obsidian/app.json"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(f"Inhalt {rel}", "utf-8")
    return root


def test_a_day_gives_one_complete_checked_zip(brain: Path, tmp_path: Path) -> None:
    dest = tmp_path / "OneDrive" / "Ace-Sicherung"
    path = vault_backup.create(brain, dest, date(2026, 11, 17))
    assert path is not None and path.name == "Noah-Vault-2026-11-17.zip"
    with zipfile.ZipFile(path) as archive:
        names = sorted(archive.namelist())
        assert "Vault/04 Trading/Regeln.md" in names and "Vault/.obsidian/app.json" in names
        assert archive.read("Vault/00 Start.md").decode() == "Inhalt 00 Start.md"
    assert vault_backup.create(brain, dest, date(2026, 11, 17)) is None  # once a day
    assert [p.name for p in dest.iterdir()] == [path.name]  # no temp file left behind


def test_only_the_newest_14_of_aces_own_zips_stay(brain: Path, tmp_path: Path) -> None:
    dest = tmp_path / "backup"
    dest.mkdir()
    (dest / "Noahs-eigene-Datei.zip").write_text("bleibt", "utf-8")  # never touched
    start = date(2026, 11, 1)
    for n in range(16):
        vault_backup.create(brain, dest, start + timedelta(days=n))
    kept = sorted(p.name for p in dest.glob("Noah-Vault-*.zip"))
    assert (
        len(kept) == 14 and kept[0] == "Noah-Vault-2026-11-03.zip" and kept[-1] == "Noah-Vault-2026-11-16.zip"
    )
    assert (dest / "Noahs-eigene-Datei.zip").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows feature")
def test_a_junction_inside_the_vault_is_not_followed(brain: Path, tmp_path: Path) -> None:
    outside = tmp_path / "ganze-platte"
    outside.mkdir()
    (outside / "geheim.txt").write_text("nicht sichern", "utf-8")
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(brain / "Link"), str(outside)], check=True, capture_output=True
    )
    path = vault_backup.create(brain, tmp_path / "b", date(2026, 11, 17))
    assert path is not None
    with zipfile.ZipFile(path) as archive:
        assert not any("geheim" in n or n.startswith("Vault/Link") for n in archive.namelist())
    os.rmdir(brain / "Link")  # removes only the junction, never its target


def test_a_missing_vault_is_an_error_not_an_empty_backup(tmp_path: Path) -> None:
    with pytest.raises(vault_backup.VaultBackupError):
        vault_backup.create(tmp_path / "fehlt", tmp_path / "b", date(2026, 11, 17))
    assert not (tmp_path / "b").exists()


class Kill:
    on = False

    def is_set(self) -> bool:
        return self.on


def test_the_clock_writes_the_berlin_day_and_never_under_the_kill_switch(brain: Path, tmp_path: Path) -> None:
    dest, kill = tmp_path / "b", Kill()
    clock = VaultBackupClock(
        brain, dest, killswitch=kill, clock=lambda: datetime(2026, 11, 16, 23, 30, tzinfo=UTC)
    )
    kill.on = True
    asyncio.run(clock.round())
    assert not dest.exists()
    kill.on = False
    asyncio.run(clock.round())
    assert [p.name for p in dest.iterdir()] == ["Noah-Vault-2026-11-17.zip"]  # 00:30 in Berlin
    broken = VaultBackupClock(tmp_path / "fehlt", dest, killswitch=kill)
    asyncio.run(broken.round())  # logged, never raised


def test_the_kill_switch_stops_it_between_two_files(brain: Path, tmp_path: Path) -> None:
    """Codex r1: Not-Aus during the ZIP → nothing replaced, no old backup removed, no temp file left."""
    dest = tmp_path / "b"
    for n in range(14):
        vault_backup.create(brain, dest, date(2026, 11, 1) + timedelta(days=n))
    before = sorted(p.name for p in dest.iterdir())
    calls = iter([True, True, False])
    with pytest.raises(vault_backup.VaultBackupError, match="Not-Aus"):
        vault_backup.create(brain, dest, date(2026, 11, 20), go=lambda: next(calls, False))
    assert sorted(p.name for p in dest.iterdir()) == before


def test_an_unreadable_folder_fails_the_backup(
    brain: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r1: os.walk would skip it silently — an incomplete backup must never count."""
    real = os.walk

    def walk(top: object, onerror: object = None, **kw: object) -> object:
        for item in real(top, **kw):  # type: ignore[arg-type]
            yield item
            if onerror is not None:
                onerror(PermissionError("verweigert"))  # type: ignore[operator]

    monkeypatch.setattr(vault_backup.os, "walk", walk)
    with pytest.raises(vault_backup.VaultBackupError, match="nicht lesbar"):
        vault_backup.create(brain, tmp_path / "b", date(2026, 11, 17))
