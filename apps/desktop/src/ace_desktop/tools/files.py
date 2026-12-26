"""File tools (M2, PLAN §10): read, list, write, append, trash.

Port of Ace 1 ``tools/files.py``, with the guard moved into the kernel: every path argument is
declared in ``path_args`` (so the policy blocks secret files and protected paths before the call),
and every open goes through ``env.policy.open_guarded``, which re-resolves the path and re-checks the
opened handle — a link swapped in between the check and the open is caught there, not here.

Deleting means the recycle bin (``send2trash``), never a hard delete: Noah can always undo it.
Overwriting/appending keeps the before-value in ``data/undo/files`` (PLAN §12 undo journal): ``files.undo``
puts it back — only while the file still holds exactly what Ace wrote (a later edit by Noah is never lost).
Relative paths are refused: the process working directory is not something Noah can see or mean.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ace_kernel.tools import ToolRegistry
from send2trash import send2trash

from . import ToolEnv

READ_CAP_BYTES = 1_000_000  # text read cap; larger files are cut and marked
WRITE_CAP_BYTES = 1_000_000
LIST_CAP = 500
UNDO_COPY_CAP = 50_000_000  # a bigger file is not overwritten at all: no overwrite without a before-value
UNDO_KEEP = timedelta(days=30)
_COPY_NAME = re.compile(r"\d{8}T\d{12}-(?:[0-9a-f]{8}|\d{1,6})\.bak")
_WRITES = threading.Lock()  # one file change (snapshot → journal → write, or check → restore) at a time

_trash = send2trash


class FileToolError(RuntimeError):
    """Message is German and goes to Noah as is."""


def _check_absolute(path: str) -> str:
    text = str(path or "").strip().strip('"')
    if not text:
        raise FileToolError("Kein Pfad angegeben.")
    if not (text.startswith("~") or Path(text).is_absolute()):
        raise FileToolError(
            f"Bitte einen vollständigen Pfad angeben (z. B. C:\\… oder ~\\…), nicht „{text}“."
        )
    return text


def _entry(entry: os.DirEntry[str]) -> dict[str, Any]:
    try:
        stat = entry.stat()
        is_dir = entry.is_dir()
    except OSError:
        return {"name": entry.name, "type": "unbekannt"}
    return {
        "name": entry.name,
        "type": "ordner" if is_dir else "datei",
        "size": None if is_dir else stat.st_size,
        "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
    }


class UndoJournal:
    """Before-values of Ace's file writes: one JSON line per write, the old bytes as a separate copy.

    An entry is ``{path, at, kind, after}``: ``kind`` "new" (file did not exist → undo = recycle bin),
    "copy" (old bytes in ``copy``) or "size" (append: old length in ``size``). ``after`` is the hash of the
    file right after Ace's write — undo refuses when the file has changed since. The journal lives in Ace's
    own data folder (protected from every tool); one lock serialises all journal changes in this process.
    """

    _lock = threading.Lock()

    def __init__(self, root: Path, clock: Any) -> None:
        self.root = root
        self.clock = clock

    def _entries(self) -> list[dict[str, Any]]:
        try:
            lines = (self.root / "journal.jsonl").read_text("utf-8").splitlines()
        except FileNotFoundError:
            return []
        out = []
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            copy = e.get("copy") if isinstance(e, dict) else None
            if isinstance(e, dict) and (
                copy is None or (isinstance(copy, str) and _COPY_NAME.fullmatch(copy))
            ):
                out.append(e)  # a copy name is only ever a bare name inside the journal folder
        return out

    def _save(self, entries: list[dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.root / f"journal.{uuid.uuid4().hex}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in entries))
            fh.flush()
            os.fsync(fh.fileno())
        _durable_replace(tmp, self.root / "journal.jsonl")

    def record(self, entry: dict[str, Any], old: bytes | None) -> None:
        """Called BEFORE the target is touched: the before-value is on disk first."""
        with self._lock:
            now = self.clock()
            entries = self._entries()
            keep = [e for e in entries if now - datetime.fromisoformat(e["at"]) <= UNDO_KEEP]
            entry["at"] = now.isoformat()
            if old is not None:
                self.root.mkdir(parents=True, exist_ok=True)
                entry["copy"] = f"{now:%Y%m%dT%H%M%S%f}-{uuid.uuid4().hex[:8]}.bak"
                with open(self.root / entry["copy"], "xb") as fh:
                    fh.write(old)
                    fh.flush()
                    os.fsync(fh.fileno())
            self._save([*keep, entry])
            for e in entries:  # expired copies go only after the journal no longer names them
                if e not in keep and e.get("copy"):
                    (self.root / e["copy"]).unlink(missing_ok=True)

    def latest(self, path: str) -> dict[str, Any] | None:
        with self._lock:
            return next((e for e in reversed(self._entries()) if e.get("path") == path), None)

    def drop(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._save([e for e in self._entries() if e != entry])
            if entry.get("copy"):
                (self.root / entry["copy"]).unlink(missing_ok=True)


def _durable_replace(src: Path, dst: Path) -> None:
    """``os.replace`` that is on disk when it returns: the journal must survive a power loss before the target
    changes. Windows: MoveFileEx with WRITE_THROUGH; elsewhere: fsync of the folder."""
    if os.name == "nt":
        import ctypes

        flags = 0x1 | 0x8  # MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH
        if not ctypes.windll.kernel32.MoveFileExW(str(src), str(dst), flags):
            raise ctypes.WinError()
        return
    os.replace(src, dst)
    folder = os.open(dst.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _replace(fh: Any, data: bytes) -> None:
    fh.seek(0)
    fh.write(data)
    fh.truncate()
    fh.flush()
    os.fsync(fh.fileno())


def register(registry: ToolRegistry, env: ToolEnv) -> None:
    policy = env.policy
    journal = UndoJournal(env.data_dir / "undo" / "files", env.clock)

    @registry.tool(
        domain="files",
        operation="read",
        mutating=False,
        name="files.read",
        path_args=("path",),
        taint_source="file",  # file content is foreign content: the kernel taints the job afterwards
    )
    def read(path: str) -> str:
        """Liest eine Textdatei (höchstens 1 MB; Größeres wird gekürzt)."""
        raw = _check_absolute(path)
        if Path(policy.guard_path(raw, mutating=False)).is_dir():
            raise FileToolError(f"„{raw}“ ist ein Ordner — dafür gibt es files.list.")
        with policy.open_guarded(raw, "rb") as fh:
            data = fh.read(READ_CAP_BYTES + 1)
        if b"\x00" in data[:8192]:
            raise FileToolError(f"„{raw}“ ist keine Textdatei.")
        truncated = len(data) > READ_CAP_BYTES
        text = data[:READ_CAP_BYTES].decode("utf-8-sig", errors="replace")
        if truncated:
            text += "\n\n[… gekürzt: Datei ist größer als 1 MB]"
        return text

    @registry.tool(domain="files", operation="read", mutating=False, name="files.list", path_args=("path",))
    def list_dir(path: str) -> dict[str, Any]:
        """Listet den Inhalt eines Ordners (Ordner zuerst, höchstens 500 Einträge)."""
        raw = _check_absolute(path)
        resolved = policy.guard_path(raw, mutating=False)
        if not resolved.exists():
            raise FileToolError(f"„{raw}“ gibt es nicht.")
        if not resolved.is_dir():
            raise FileToolError(f"„{raw}“ ist eine Datei, kein Ordner.")
        with os.scandir(resolved) as it:
            entries = sorted(it, key=lambda e: (not e.is_dir(), e.name.casefold()))
        return {
            "path": str(resolved),
            "entries": [_entry(e) for e in entries[:LIST_CAP]],
            "truncated": len(entries) > LIST_CAP,
        }

    def _write(raw_path: str, text: str, mode: str) -> int:
        raw = _check_absolute(raw_path)
        data = text.encode("utf-8")
        if len(data) > WRITE_CAP_BYTES:
            raise FileToolError("Text ist größer als 1 MB — so viel schreibe ich nicht auf einmal.")
        target = policy.guard_path(raw, mutating=True)
        if target.is_dir():
            raise FileToolError(f"„{raw}“ ist ein Ordner.")
        with _WRITES:
            return _change(raw, target, data, mode)

    def _change(raw: str, target: Path, data: bytes, mode: str) -> int:
        existed = target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        with policy.open_guarded(raw, "r+b") as fh:
            if os.fstat(fh.fileno()).st_size > UNDO_COPY_CAP:
                raise FileToolError(f"„{raw}“ ist größer als 50 MB — ohne Vorher-Kopie ändere ich sie nicht.")
            old = fh.read()
            after = old + data if mode == "ab" else data
            entry: dict[str, Any] = {"path": str(target), "after": _sha(after)}
            if not existed and not old:
                entry["kind"] = "new"
            elif mode == "ab":
                entry.update(kind="size", size=len(old))
            else:
                entry["kind"] = "copy"
            journal.record(entry, old if entry["kind"] == "copy" else None)  # before a single byte changes
            try:
                _replace(fh, after)
            except BaseException:
                _replace(fh, old)
                journal.drop(entry)
                raise
        return len(data)

    @registry.tool(domain="files", operation="write", mutating=True, name="files.write", path_args=("path",))
    def write(path: str, text: str) -> str:
        """Schreibt eine Textdatei (UTF-8). Eine bestehende Datei wird überschrieben."""
        size = _write(path, text, "wb")
        return f"Gespeichert: {path} ({size} Bytes)."

    @registry.tool(domain="files", operation="write", mutating=True, name="files.append", path_args=("path",))
    def append(path: str, text: str) -> str:
        """Hängt Text ans Ende einer Datei an (legt sie an, falls es sie nicht gibt)."""
        size = _write(path, text, "ab")
        return f"An {path} angehängt ({size} Bytes)."

    @registry.tool(domain="files", operation="delete", mutating=True, name="files.trash", path_args=("path",))
    def trash(path: str) -> str:
        """Verschiebt eine Datei oder einen Ordner in den Papierkorb (rückgängig machbar)."""
        raw = _check_absolute(path)
        resolved = policy.guard_path(raw, mutating=True)
        # A link/junction itself goes to the bin, not the folder it points to (both forms were checked).
        link = Path(os.path.abspath(raw)) if not raw.startswith("~") else None
        target = link if link is not None and (link.is_symlink() or link.is_junction()) else resolved
        if not os.path.lexists(target):
            raise FileToolError(f"„{raw}“ gibt es nicht.")
        _trash(str(target))
        return f"In den Papierkorb verschoben: {raw}"

    @registry.tool(domain="files", operation="write", mutating=True, name="files.undo", path_args=("path",))
    def undo(path: str) -> str:
        """Macht Aces letzte Änderung an einer Datei rückgängig (Vorher-Stand, bis 30 Tage)."""
        raw = _check_absolute(path)
        target = policy.guard_path(raw, mutating=True)
        with _WRITES:
            return _restore(raw, target)

    def _restore(raw: str, target: Path) -> str:
        entry = journal.latest(str(target))
        if entry is None:
            raise FileToolError(f"Für „{raw}“ habe ich keinen Vorher-Stand.")
        with policy.open_guarded(raw, "r+b") as fh:  # check and restore on ONE verified handle
            now = fh.read()
            if _sha(now) != entry["after"]:
                raise FileToolError(
                    f"„{raw}“ wurde seit meiner Änderung verändert — ich stelle nichts zurück."
                )
            if entry["kind"] != "new":
                kept = (journal.root / entry["copy"]).read_bytes() if entry["kind"] == "copy" else None
                _replace(fh, kept if kept is not None else now[: entry["size"]])
        if entry["kind"] == "new":
            _trash(str(target))  # a change in this instant still lands in the recycle bin, never gone
        journal.drop(entry)
        return f"Zurückgestellt: {raw}"
