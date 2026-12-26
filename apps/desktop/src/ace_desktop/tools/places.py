"""Everyday file and PC requests (2026-11-27, Noah: „wenn ich sage, öffne das und das, soll er das können …
er soll alles können, was ich von ihm will“).

``files.find``   „Wo ist meine Datei X?“ — searches Noah's own places by name (``tools.find``).
``files.open``   opens a document or media file with its own program — never programs, scripts or shortcuts.
``files.mkdir``  a new folder.
``files.move``   / ``files.copy`` — never overwrite anything; a move can always be moved back.
``system.lock``  locks the PC (Win+L).
``system.power`` sleep / restart / shut down — always asks (``policy.yaml``): it ends Ace and unsaved work.

Every path argument is declared in ``path_args``: the policy blocks secrets, network paths and protected
places (Ace's own checkout for changes) before the call; the tools re-check with ``guard_path`` right
before they act.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ace_kernel.tools import ToolRegistry

from .. import keys
from . import Spoken, ToolEnv, find
from .apps import _SECRET_FOLDER, shell_execute

_WIN = sys.platform == "win32"
_POWER = {
    "neustart": ("shutdown.exe", '/r /t 30 /c "Ace startet den PC in 30 Sekunden neu."'),
    "herunterfahren": ("shutdown.exe", '/s /t 30 /c "Ace faehrt den PC in 30 Sekunden herunter."'),
}  # fmt: skip
_POWER_WORDS = {
    "sleep": "ruhezustand", "schlafen": "ruhezustand", "standby": "ruhezustand",
    "energiesparen": "ruhezustand",
    "restart": "neustart", "neu starten": "neustart", "reboot": "neustart",
    "shutdown": "herunterfahren", "ausschalten": "herunterfahren", "aus": "herunterfahren",
}  # fmt: skip


_SECRET_SUFFIXES = frozenset({".pem", ".key", ".pfx", ".p12", ".kdbx", ".ppk", ".gpg", ".asc", ".keystore"})


def _secret_name(name: str) -> bool:
    """File names that hold keys or tokens wherever they lie (``id_ed25519``, ``.env``, ``*.pem`` …)."""
    low = name.casefold()
    return (
        low.startswith(("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".env", "credentials", "cookies"))
        or Path(low).suffix in _SECRET_SUFFIXES
        or low in {"known_hosts", "authorized_keys", ".netrc", ".npmrc", ".pypirc", "token.json"}
    )


def _walk_failed(error: OSError) -> None:
    """A folder that cannot be read inside a copy/move: stop — never a half copy reported as done, never a
    move of contents that were not checked (Codex 27.11.)."""
    raise PlaceError(f"Ein Ordner darin ließ sich nicht lesen ({error.filename}) — ich breche ab.") from error


class PlaceError(RuntimeError):
    """German message, goes to Noah as is."""


def _absolute(path: str) -> str:
    text = str(path or "").strip().strip('"')
    if not text:
        raise PlaceError("Kein Pfad angegeben.")
    if not (text.startswith("~") or Path(text).is_absolute()):
        raise PlaceError(f"Bitte einen vollständigen Pfad angeben (z. B. C:\\… oder ~\\…), nicht „{text}“.")
    return text


_ORDINALS = {
    "erste": 1, "ersten": 1, "zweite": 2, "zweiten": 2, "dritte": 3, "dritten": 3, "vierte": 4, "vierten": 4,
    "fuenfte": 5, "fünfte": 5, "fünften": 5, "letzte": -1,
}  # fmt: skip


def _spoken_hits(query: str, hits: list[find.Hit], complete: bool) -> str:
    """What Ace says after a search: names + their folder, numbered, at most five read out."""
    tail = "" if complete else " Ich habe nicht alle Ordner geschafft — sag mir genauer, wo es liegt."
    if not hits:
        return f"Zu „{query}“ habe ich in deinen Ordnern nichts gefunden.{tail}"
    parts = []
    for number, hit in enumerate(hits[:5], start=1):
        where = Path(hit.path).parent.name or str(Path(hit.path).parent)
        kind = "Ordner " if hit.is_dir else ""
        parts.append(f"{number}. {kind}„{Path(hit.path).name}“ in {where}")
    more = f" und {len(hits) - 5} weitere" if len(hits) > 5 else ""
    one = len(hits) == 1
    intro = "Ich habe einen Treffer:" if one else f"Ich habe {len(hits)} Treffer:"
    ask = " Soll ich ihn öffnen?" if one else " Welchen soll ich öffnen?"
    return f"{intro} {'; '.join(parts)}{more}.{ask}{tail}"


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M") if ts else ""


PROMPT_FRESH_S = 15 * 60
MAX_PROMPT = 8_000  # it rides along whole in the next sentences' context: a follow-up never loses a part
_PROMPT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


_DRAFT: list[tuple[float, str]] = []


def last_prompt() -> str:
    """The newest draft as Ace wrote it, while Noah may still be working on it; "" otherwise."""
    return _DRAFT[0][1] if _DRAFT and time.monotonic() - _DRAFT[0][0] <= PROMPT_FRESH_S else ""


def register(
    registry: ToolRegistry,
    env: ToolEnv,
    *,
    launcher: Callable[[str, str | None], int | None] = shell_execute,
    lock: Callable[[], bool] | None = None,
    roots: Callable[[], list[Path]] | None = None,
    suspend: Callable[[], bool] | None = None,
) -> None:
    policy = env.policy
    places = roots or (lambda: find.roots_for(env))
    found: list[tuple[float, list[str]]] = []  # the last search: (when, paths in spoken order)

    def _from_list(text: str) -> str | None:
        """„2“ / „Nr. 2“ / „die zweite“ → that hit of the last search (at most 15 min old), else None."""
        word = str(text or "").strip().casefold().removeprefix("nr.").removeprefix("nummer").strip()
        number = _ORDINALS.get(word.removeprefix("die ").removeprefix("den ").removeprefix("das ").strip())
        if number is None and word.isdigit():
            number = int(word)
        if number is None:
            return None
        if not found or time.monotonic() - found[0][0] > 15 * 60:
            raise PlaceError("Ich habe gerade keine Suchliste — sag mir, was ich suchen soll.")
        paths = found[0][1]
        if number == -1:  # „die letzte“
            number = len(paths)
        if not 1 <= number <= len(paths):
            raise PlaceError(f"In der letzten Suche gab es nur {len(paths)} Treffer.")
        return paths[number - 1]

    @registry.tool(domain="files", operation="read", mutating=False, name="files.find")
    def find_files(query: str, art: str = "egal") -> Spoken:
        """Sucht Dateien oder Ordner nach Namen in Noahs Ordnern (Desktop, Downloads, Dokumente, Bilder,
        Videos, Musik, OneDrive, ClipCutter, Beat-Sync, Shop, Brain, Ace) — nie die ganze Platte, nie AppData.

        art: „egal“ (Standard), „ordner“ oder „datei“. Liefert die besten Treffer (genauer Name zuerst, dann
        die neuesten), nummeriert. Danach öffnen: files.open mit der Nummer („öffne die zweite“ → path = „2“)
        oder dem ganzen Pfad.
        """
        kind = art if art in ("egal", "ordner", "datei") else "egal"
        hits, complete = find.search(query, places(), kind=kind)
        shown: list[find.Hit] = []
        for hit in hits:
            try:
                policy.guard_path(hit.path, mutating=False)
            except (PermissionError, OSError, ValueError):
                continue  # secrets and network places are never named
            shown.append(hit)
        found[:] = [(time.monotonic(), [h.path for h in shown])]  # „öffne die zweite“ refers to this list
        return Spoken(_spoken_hits(query, shown, complete))

    # not mutating (Codex 31.59 kept): it changes no file, only documents/media open (extension allowlist,
    # never programs/scripts/macros) — as a write it would get the write-path rules and refuse „Treffer 2“
    @registry.tool(domain="files", operation="open", mutating=False, name="files.open", path_args=("path",))
    def open_file(path: str) -> str:
        """Öffnet eine Datei mit ihrem eigenen Programm (PDF, Bilder, Videos, Musik, Text, Office-Dateien) —
        ganzer Pfad oder die Nummer aus der letzten files.find-Suche („2“; dann auch Ordner). Programme,
        Skripte, Verknüpfungen und Makro-Dokumente öffnet Ace so nie."""
        raw = _from_list(path) or _absolute(path)
        resolved = policy.guard_path(raw, mutating=False)
        if not resolved.exists():
            raise PlaceError(f"„{raw}“ gibt es nicht.")
        if resolved.is_dir():
            if str(path).strip() == raw:
                raise PlaceError(f"„{raw}“ ist ein Ordner — den öffne ich mit apps.open.")
            if not find.local_place(str(resolved)):
                raise PlaceError(f"Den Ordner „{resolved}“ öffne ich nicht selbst.")
            env.killswitch.ensure_allowed()
            launcher("explorer.exe", f'"{resolved}"')
            return f"Ordner „{resolved.name}“ wird im Explorer geöffnet."
        if resolved.suffix.lower() not in find.OPENABLE:
            raise PlaceError(
                f"„{resolved.name}“ öffne ich nicht selbst — nur Dokumente und Medien, "
                "keine Programme oder Skripte."
            )
        env.killswitch.ensure_allowed()
        launcher(str(resolved), None)
        return f"Datei „{resolved.name}“ wird geöffnet."

    # no path argument: the folder is fixed, the model never chooses where it writes
    @registry.tool(domain="files", operation="write", mutating=True, name="prompt.draft")
    def prompt_draft(text: str, frage: str = "") -> str:
        """Legt einen Prompt für eine KI als Textdatei an und öffnet ihn im Editor: text = der ganze Prompt,
        frage = höchstens eine kurze Rückfrage an Noah."""
        text = _PROMPT_CONTROL.sub("", text) if isinstance(text, str) else ""
        if not text.strip() or len(text) > MAX_PROMPT:
            raise PlaceError("Prompt fehlt oder ist zu lang (höchstens 8.000 Zeichen).")
        if keys.redact(text) != text:
            raise PlaceError("Das sieht nach einem Schlüssel oder Passwort aus — das schreibe ich nicht auf.")
        env.killswitch.ensure_allowed()
        folder = env.data_dir / "prompts"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"Prompt-{datetime.now():%Y-%m-%d_%H%M%S_%f}.txt"
        path.write_text(text, "utf-8")
        _DRAFT[:] = [(time.monotonic(), text)]
        launcher(str(path), None)
        ask = keys.redact(" ".join(str(frage).split()))[:200]
        return Spoken("Der Prompt liegt im Editor." + (f" {ask}" if ask.endswith("?") else ""))

    @registry.tool(domain="files", operation="write", mutating=True, name="files.mkdir", path_args=("path",))
    def make_dir(path: str) -> str:
        """Legt einen neuen Ordner an (auch mehrere Ebenen)."""
        raw = _absolute(path)
        target = policy.guard_path(raw, mutating=True)
        if target.exists():
            return f"Den Ordner „{raw}“ gibt es schon." if target.is_dir() else f"„{raw}“ ist eine Datei."
        env.killswitch.ensure_allowed()
        target.mkdir(parents=True)
        return f"Ordner angelegt: {target}"

    def _check_tree(source: Path) -> int:
        """Every entry below a folder that is copied or moved: no links, no secrets, kill switch between them
        (Codex 27.11.: copying a parent of ``.ssh`` must not copy the keys)."""
        count = 0
        for folder, dirs, files in os.walk(source, followlinks=False, onerror=_walk_failed):
            for name in (*dirs, *files):
                _check_entry(source, Path(folder) / name)
                count += 1
                if count > 20_000:
                    raise PlaceError(
                        "Der Ordner hat über 20.000 Einträge — das mache ich nicht in einem Rutsch."
                    )
        return count

    def _check_entry(source: Path, full: Path) -> None:
        """One entry: no link, no secret, not protected — also while it is really copied (Codex r1 R1.11)."""
        name = full.name
        env.killswitch.ensure_allowed()
        if full.is_symlink() or full.is_junction():
            raise PlaceError(
                f"In „{source}“ liegt eine Verknüpfung ({full.name}) — "
                "so etwas kopiere oder verschiebe ich nicht."
            )
        try:
            if _SECRET_FOLDER.search(str(full) + "\\") or _secret_name(name):
                raise PermissionError(str(full))  # keys/tokens anywhere, not only in ~\.ssh
            policy.guard_path(str(full), mutating=False)
        except PermissionError as exc:
            raise PlaceError(
                f"In „{source}“ liegt etwas Geschütztes ({full.name}) — ich lasse den Ordner, wie er ist."
            ) from exc

    def _copy_file(src: Path, dst: Path) -> None:
        """Exclusive create: a file that appears at ``dst`` meanwhile is never overwritten (Codex 27.11.)."""
        env.killswitch.ensure_allowed()
        with open(src, "rb") as fin, open(dst, "xb") as fout:
            while chunk := fin.read(1024 * 1024):
                env.killswitch.ensure_allowed()
                fout.write(chunk)
        shutil.copystat(src, dst)

    def _numbered(source: str | None, target: str | None, nummer: int, ziel_nummer: int) -> tuple[str, str]:
        """Paths or numbers of the last search (Codex r2: the spoken list names no full paths). A number
        is its own field: a bare „1“ in a path field would be checked as a path in Ace's own folder."""
        src = _from_list(str(int(nummer))) if nummer else source
        dst = _from_list(str(int(ziel_nummer))) if ziel_nummer else target
        if not src or not dst:
            raise PlaceError("Was soll wohin? Sag mir Quelle und Ziel (Pfad oder Nummer aus der Suche).")
        return src, dst

    def _pair(src: str, dst: str, *, moving: bool) -> tuple[Path, Path]:
        source = policy.guard_path(_absolute(src), mutating=moving)
        target = policy.guard_path(_absolute(dst), mutating=True)
        if not os.path.lexists(source):
            raise PlaceError(f"„{src}“ gibt es nicht.")
        if _SECRET_FOLDER.search(str(source) + "\\") or _secret_name(source.name):
            raise PlaceError(
                f"„{source.name}“ sieht nach Schlüsseln/Zugangsdaten aus — das fasse ich nicht an."
            )
        if target.is_dir():  # "verschieb X nach Downloads" → into the folder, same name
            target = policy.guard_path(str(target / source.name), mutating=True)
        if os.path.lexists(target):
            raise PlaceError(f"„{target}“ gibt es schon — ich überschreibe nichts.")
        if source.is_dir() and str(target).casefold().startswith(str(source).casefold() + os.sep):
            raise PlaceError("Einen Ordner kann ich nicht in sich selbst verschieben oder kopieren.")
        if not target.parent.is_dir():
            raise PlaceError(f"Den Zielordner „{target.parent}“ gibt es nicht.")
        env.killswitch.ensure_allowed()
        return source, target

    @registry.tool(
        domain="files", operation="write", mutating=True, name="files.move", path_args=("source", "target")
    )
    def move(
        source: str | None = None, target: str | None = None, nummer: int = 0, ziel_nummer: int = 0
    ) -> str:
        """Verschiebt oder benennt eine Datei/einen Ordner um. Überschreibt nie etwas (rückgängig:
        zurückschieben). source/target: ganze Pfade; statt source/target geht nummer/ziel_nummer = Nummer
        aus der letzten files.find-Suche („verschieb die zweite nach Downloads“: nummer=2)."""
        src, dst = _pair(*_numbered(source, target, nummer, ziel_nummer), moving=True)
        if src.is_dir():
            _check_tree(src)
        if os.path.splitdrive(str(src))[0].casefold() != os.path.splitdrive(str(dst))[0].casefold():
            raise PlaceError("Zwischen zwei Laufwerken verschiebe ich nicht — kopieren geht (files.copy).")
        env.killswitch.ensure_allowed()
        os.rename(src, dst)  # Windows: never replaces an existing target, atomic on one drive
        return f"Verschoben: {src} → {dst}"

    @registry.tool(
        domain="files", operation="write", mutating=True, name="files.copy", path_args=("source", "target")
    )
    def copy(
        source: str | None = None, target: str | None = None, nummer: int = 0, ziel_nummer: int = 0
    ) -> str:
        """Kopiert eine Datei oder einen Ordner. Überschreibt nie etwas. source/target: ganze Pfade; statt
        source/target geht nummer/ziel_nummer = Nummer aus der letzten files.find-Suche."""
        src, dst = _pair(*_numbered(source, target, nummer, ziel_nummer), moving=False)
        if not src.is_dir():
            if src.is_symlink():
                raise PlaceError("Verknüpfungen kopiere ich nicht.")
            _copy_file(src, dst)
            return f"Kopiert: {src} → {dst}"
        count = _check_tree(src)
        dst.mkdir()  # fails if it appeared meanwhile
        for folder, dirs, files in os.walk(src, followlinks=False, onerror=_walk_failed):
            here = dst / Path(folder).relative_to(src)
            for name in dirs:
                _check_entry(src, Path(folder) / name)  # a „.ssh“ that appeared after the first check
                (here / name).mkdir()
            for name in files:
                _check_entry(src, Path(folder) / name)  # an „.env“ a dev server wrote meanwhile
                _copy_file(Path(folder) / name, here / name)
        return f"Kopiert: {src} → {dst} ({count} Einträge)"

    @registry.tool(domain="system", operation="lock", mutating=True, name="system.lock")
    def lock_pc() -> str:
        """Sperrt den PC (wie Windows+L). Ace läuft weiter."""
        env.killswitch.ensure_allowed()
        locked = lock() if lock is not None else bool(_WIN and ctypes.windll.user32.LockWorkStation())
        if not locked:
            raise PlaceError("Den PC konnte ich nicht sperren.")
        return "PC ist gesperrt."

    @registry.tool(domain="system", operation="power", mutating=True, name="system.power")
    def power(aktion: str) -> str:
        """Ruhezustand, Neustart oder Herunterfahren des PCs — fragt immer vorher (beendet auch Ace).
        aktion: „ruhezustand“, „neustart“ oder „herunterfahren“. Neustart/Herunterfahren mit 30 s Vorlauf."""
        word = str(aktion or "").strip().casefold()
        key = word if word in (*_POWER, "ruhezustand") else _POWER_WORDS.get(word)
        if key is None:
            raise PlaceError("Sag „Ruhezustand“, „Neustart“ oder „Herunterfahren“.")
        env.killswitch.ensure_allowed()
        if key == "ruhezustand":
            asleep = (
                suspend()
                if suspend is not None
                else bool(_WIN and ctypes.windll.powrprof.SetSuspendState(False, False, False))
            )
            if not asleep:
                raise PlaceError("Der PC wollte nicht in den Ruhezustand.")
            return "PC war im Ruhezustand."
        program, args = _POWER[key]
        launcher(program, args)
        return {"neustart": "PC startet in 30 Sekunden neu.",
                "herunterfahren": "PC fährt in 30 Sekunden herunter."}[key]  # fmt: skip
