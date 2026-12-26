"""Daily backup of Noah's Brain.

One ZIP per day of the whole ``brain`` folder (``config/paths.yaml``) into ``vault_backup`` (OneDrive, so a
broken disk or a Windows reset loses at most a day). A ZIP, not a folder copy: Obsidian never opens the copy
by mistake and edits the wrong vault. Written to a temp name, checked (``testzip``), then renamed — a crash
leaves no half file under the real name. The newest ``KEEP`` stay; only Ace's own ``Noah-Vault-<day>.zip``
files are ever removed. Links/junctions inside the vault are not followed (a junction could point at a whole
drive).
"""

from __future__ import annotations

import os
import re
import uuid
import zipfile
from collections.abc import Callable
from datetime import date
from pathlib import Path

KEEP = 14
MAX_BYTES = 500 * 1024 * 1024  # the vault is ~10 MB; far more is not a vault (a junction, a video dump)
_NAME = re.compile(r"^Noah-Vault-(\d{4}-\d{2}-\d{2})\.zip$")


class VaultBackupError(RuntimeError):
    """German, goes to the log as is."""


def name_for(day: date) -> str:
    return f"Noah-Vault-{day.isoformat()}.zip"


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _unreadable(exc: OSError) -> None:
    # a folder os.walk cannot read would be left out silently — an incomplete backup that later pushes the
    # complete ones out of the newest 14 (Codex r1)
    raise VaultBackupError(f"Vault-Ordner nicht lesbar ({type(exc).__name__}) — keine Sicherung.")


def _files(src: Path) -> list[Path]:
    out: list[Path] = []
    for root, dirs, files in os.walk(src, onerror=_unreadable):  # os.walk does not follow links into dirs
        here = Path(root)
        dirs[:] = sorted(d for d in dirs if not _is_link(here / d))
        out += [here / f for f in sorted(files) if not _is_link(here / f)]
    return out


def _readable(path: Path, count: int | None = None) -> bool:
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.testzip() is None and count in (None, len(archive.namelist()))
    except Exception:  # noqa: BLE001 — damaged data also raises zlib.error/EOFError: all mean „unreadable“
        return False


def create(
    src: Path, dest: Path, day: date, *, keep: int = KEEP, go: Callable[[], bool] = lambda: True
) -> Path | None:
    """Today's ZIP in ``dest`` — None when it is already there. ``go`` false (kill switch) stops it between
    two files: nothing replaced, nothing removed. Raises ``VaultBackupError``."""

    def gate() -> None:
        if not go():
            raise VaultBackupError("Abgebrochen (Not-Aus).")

    if not src.is_dir() or _is_link(src):
        raise VaultBackupError(f"Vault-Ordner fehlt: {src}")
    if dest.resolve().is_relative_to(
        src.resolve()
    ):  # the cleanup would delete inside the vault (Codex 23.05)
        raise VaultBackupError(f"Sicherungsziel liegt im Vault: {dest}")
    gate()
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / name_for(day)
    if target.exists():
        if _readable(target):
            return None
        target.unlink()  # a crash left today's ZIP broken: build it again (Codex 23.06)
    files = _files(src)
    if sum(f.stat().st_size for f in files) > MAX_BYTES:
        raise VaultBackupError(
            "Vault größer als 500 MB — keine Sicherung (Verknüpfung oder Video im Vault?)."
        )
    gate()  # the scan above takes a moment: the switch may have flipped (Codex r2)
    tmp = dest / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                gate()
                archive.write(path, path.relative_to(src.parent).as_posix())
        with open(tmp, "rb+") as fh:  # on the disk before it gets the real name (hard resets, Codex 23.06)
            os.fsync(fh.fileno())
        if not _readable(tmp, len(files)):
            raise VaultBackupError("Sicherung ist beschädigt — verworfen.")
        gate()
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    for old in sorted((p for p in dest.iterdir() if _NAME.match(p.name)), reverse=True)[keep:]:
        gate()
        old.unlink()
    return target
