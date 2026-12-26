"""Backups of Ace's own data on the PC (M7, runbook): the SQLite databases in ``data/``.

* ``create`` — every ``data/*.db`` copied with SQLite's online backup API (consistent while Ace runs),
  each copy checked with ``PRAGMA integrity_check``, into ``data/backups/<UTC timestamp>/``; the newest
  ``KEEP`` (14) stay, older ones go. ``.env`` and keys are never part of it (CLAUDE.md: no secrets in
  backups).
* ``list`` — the snapshots, newest first.
* ``restore <name>`` — only while Ace is stopped: the current databases are first moved to
  ``data/backups/before-restore-<timestamp>/`` (nothing is lost), then the snapshot is copied back.

Backups stay on this PC (they hold mail, shop and trading data — never into a cloud folder).

    uv run python -m ace_desktop.backup create | list | restore <name>
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

KEEP = 14
_STAMP = "%Y%m%d-%H%M%S"
#: never copied, never moved by a restore: the encrypted evidence lives 90 days only (PLAN §12) — a copy in a
#: snapshot or in ``before-restore-…`` would outlive that; its key is in the Credential Manager anyway
#: ``memory_vec.db`` is only an index of the memory table, rebuilt from it after a restore (memory_search.py)
_NOT_BACKED_UP = ("evidence.db", "memory_vec.db")
#: the audit log's anchor (ace_kernel.audit): it must match the restored log, else Ace writes no audit line
#: again after a restore (Codex 23.02). Copied BEFORE the databases: it always points inside the copied log.
#: Not ``spend.json``: an older money ledger would count this month's spending too low.
_HEAD = "audit_head.json"


def _backed_up(path: Path) -> bool:
    return not any(path.name == n or path.name.startswith(n + "-") for n in _NOT_BACKED_UP)


class BackupError(RuntimeError):
    """German, goes to Noah as is."""


def _intact(path: Path) -> bool:
    """A real Ace database: not empty, has tables, passes SQLite's integrity check (a zero-byte file is an
    "ok" empty database to SQLite — Codex M7)."""
    if not path.is_file() or path.stat().st_size == 0:
        return False
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        if conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0] == 0:
            return False
        return conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:
        return False
    finally:
        conn.close()


def _dbs(data: Path) -> list[Path]:
    return sorted(p for p in data.glob("*.db") if p.is_file() and not p.is_symlink() and _backed_up(p))


def create(data: Path, *, keep: int = KEEP, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Path:
    sources = _dbs(data)
    if not sources:
        raise BackupError("Keine Datenbanken in data/ gefunden.")
    root = data / "backups"
    target = root / now().strftime(_STAMP)
    if target.exists():
        raise BackupError("Diese Sicherung gibt es schon (gleiche Sekunde).")
    tmp = root / f".{target.name}.tmp"
    tmp.mkdir(parents=True)
    try:
        if (data / _HEAD).is_file():
            shutil.copy2(data / _HEAD, tmp / _HEAD)
        for source in sources:
            copy = tmp / source.name
            # "with sqlite3.connect()" only commits — the files must really be closed before the rename
            src = sqlite3.connect(f"file:{source.as_posix()}?mode=ro", uri=True)
            dst = sqlite3.connect(copy)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            # a zero-byte source copies to an "ok" empty database and pushes a good snapshot out (Codex 23.01)
            if not _intact(copy):
                raise BackupError(f"Kopie von {source.name} ist beschädigt — Sicherung abgebrochen.")
        tmp.rename(target)  # complete or not at all
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
    for old in snapshots(data)[keep:]:
        shutil.rmtree(old, ignore_errors=True)
    return target


def snapshots(data: Path) -> list[Path]:
    root = data / "backups"
    if not root.is_dir():
        return []
    found = []
    for path in root.iterdir():
        try:
            datetime.strptime(path.name, _STAMP)
        except ValueError:
            continue  # before-restore-…, temp folders
        if path.is_dir():
            found.append(path)
    return sorted(found, key=lambda p: p.name, reverse=True)


def restore(data: Path, name: str, *, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> Path:
    """Copy a snapshot back. The databases in use are kept in ``before-restore-<stamp>`` first."""
    snapshot = data / "backups" / name
    if snapshot not in snapshots(data):
        raise BackupError(
            f"Sicherung {name!r} gibt es nicht. Vorhanden: {', '.join(p.name for p in snapshots(data)[:5])}"
        )
    for db in _dbs(data):
        try:  # an open database (Ace still running) cannot be renamed on Windows
            db.rename(db.with_suffix(".db.check"))
            db.with_suffix(".db.check").rename(db)
        except OSError:
            raise BackupError("Ace läuft noch — erst beenden, dann wiederherstellen.") from None
    copies = sorted(p for p in snapshot.glob("*.db") if _backed_up(p))
    if not copies:
        raise BackupError("Diese Sicherung ist leer — nichts wiederhergestellt.")
    stage = data / "backups" / f".restore-{now().strftime(_STAMP)}"
    stage.mkdir(parents=True)
    try:
        for copy in copies:  # checked BEFORE anything live is touched
            shutil.copy2(copy, stage / copy.name)
            if not _intact(stage / copy.name):
                raise BackupError(f"{copy.name} in der Sicherung ist beschädigt — nichts wiederhergestellt.")
        if (snapshot / _HEAD).is_file():  # older snapshots: none, the live one is parked
            shutil.copy2(snapshot / _HEAD, stage / _HEAD)
        keep = data / "backups" / f"before-restore-{now().strftime(_STAMP)}"
        keep.mkdir(parents=True)
        moved: list[Path] = []  # live files parked in ``keep``
        placed: list[Path] = []  # snapshot files already in ``data``
        try:
            # every database AND its side files — also orphaned ones: a hot -journal or -wal next to the
            # restored file would be replayed into it on the next open (Codex M7)
            live = [
                p
                for pattern in ("*.db", "*.db-wal", "*.db-shm", "*.db-journal", _HEAD)
                for p in data.glob(pattern)
            ]
            for extra in sorted(p for p in live if p.is_file() and _backed_up(p)):
                shutil.move(str(extra), keep / extra.name)
                moved.append(keep / extra.name)
            for staged in sorted([*stage.glob("*.db"), *stage.glob(_HEAD)]):
                shutil.move(str(staged), data / staged.name)
                placed.append(data / staged.name)
        except OSError:
            for item in placed:  # roll back: only what this restore put there goes …
                item.unlink(missing_ok=True)
            for item in moved:  # … and the live state comes back exactly as it was
                shutil.move(str(item), data / item.name)
            raise BackupError("Wiederherstellen fehlgeschlagen — der vorherige Stand ist zurück.") from None
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return keep


def main(argv: list[str] | None = None) -> int:
    from .paths import data_dir

    args = sys.argv[1:] if argv is None else argv
    data = data_dir()
    try:
        if args[:1] == ["create"]:
            print(f"Sicherung angelegt: {create(data)}")
        elif args[:1] == ["list"]:
            for snap in snapshots(data):
                print(snap.name)
        elif args[:1] == ["restore"] and len(args) == 2:
            kept = restore(data, args[1])
            print(f"Wiederhergestellt aus {args[1]}. Der vorherige Stand liegt in {kept}.")
        else:
            print("Aufruf: python -m ace_desktop.backup create | list | restore <name>")
            return 2
    except BackupError as exc:
        print(f"FEHLER: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
