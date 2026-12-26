"""Find Noah's files and folders by name.

Searches only Noah's own places (Desktop, Downloads, Documents, Pictures, Videos, Music, the folders from
``config/paths.yaml``, Ace's checkout) — never the whole disk, never ``AppData``, browser profiles or key
stores. Bounded by entries and time, so a question never hangs Ace. Pure file-system reads: what may be shown
or opened is decided by the callers (policy check in ``files.find``, extension allowlist in ``files.open``).
"""

from __future__ import annotations

import os
import re
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

MAX_ENTRIES = 80_000
MAX_SECONDS = 4.0
MAX_DEPTH = 10

#: Folders never walked: tools, caches, profiles, secrets, Windows' own places.
_SKIP = frozenset(
    {
        ".git", "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache",
        ".mypy_cache", "appdata", "chrome-profile", "cache", ".cache", "site-packages", "dist", "out",
        "build", ".ssh", ".gnupg", ".aws", ".azure", ".kube", "$recycle.bin", "system volume information",
        "windows", "program files", "program files (x86)", "programdata", ".obsidian", ".trash",
        "core-backups", "backups",
    }
)  # fmt: skip

#: Files Ace opens with their own program: documents and media only — never programs, scripts, shortcuts,
#: macro documents or anything a browser would run (html, svg).
OPENABLE = frozenset(
    {
        ".pdf", ".txt", ".md", ".csv", ".log", ".json", ".docx", ".xlsx", ".pptx", ".png", ".jpg",
        ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".tif", ".tiff", ".mp4", ".mov", ".mkv", ".avi",
        ".webm", ".m4v", ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac",
    }
)  # fmt: skip


def normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", str(text).casefold())


def _words(text: str) -> list[str]:
    return [w for w in re.split(r"[\W_]+", str(text).casefold()) if w]


@dataclass(frozen=True)
class Hit:
    path: str
    is_dir: bool
    modified: float
    score: int  # 3 exact name · 2 name starts with it · 1 every word in the name


def default_roots(home: Path, extra: Iterable[str | Path] = ()) -> list[Path]:
    """Noah's places, most likely first; only those that exist, each once."""
    names = (
        "OneDrive/Desktop", "Desktop", "Downloads", "OneDrive/Dokumente", "Documents", "OneDrive/Bilder",
        "Pictures", "Videos", "Music", "OneDrive",
    )  # fmt: skip
    candidates = [home / n for n in names] + [Path(e) for e in extra] + [Path(r"C:\Ace2.0-public")]
    seen: set[str] = set()
    roots = []
    for path in candidates:
        key = str(path).casefold()
        # an unreadable place stays in the list: search() then reports itself incomplete (Codex r7)
        if key in seen or root_state(path) == "excluded":
            continue
        seen.add(key)
        roots.append(path)
    return roots


def root_state(path: Path) -> str:
    """May the search start here? ``ok`` · ``excluded`` (never searched: not a local folder, a whole drive,
    a link, inside AppData/profiles …) · ``unreadable`` (could not be checked — the search is then not
    complete). Network checks run BEFORE the disk is touched; the system temp folder is allowed (tests).
    Codex 27.11. r4–r6."""
    path = Path(os.path.abspath(path))  # „C:\Users\..“ is the drive too (Codex r7)
    if len(path.parts) <= 1 or not local_place(str(path)):
        return "excluded"  # „C:\“ would be the whole drive
    try:
        if not path.exists():
            return "excluded"
        if not path.is_dir():
            return "excluded"
        real = os.path.realpath(path)
    except OSError:
        return "unreadable"
    if real.casefold() != os.path.abspath(path).casefold():
        return "excluded"
    import tempfile  # noqa: PLC0415

    temp = os.path.realpath(tempfile.gettempdir()).casefold()
    if real.casefold() == temp or real.casefold().startswith(temp + os.sep):
        return "ok"
    return "excluded" if any(part.casefold() in _SKIP for part in path.parts[1:]) else "ok"


def local_place(path: str) -> bool:
    """A folder on this PC: drive letter, no network drive, no link to a share on the way."""
    import re as _re  # noqa: PLC0415

    from .apps import _leads_to_network  # noqa: PLC0415 — shared check (apps imports find lazily)

    return bool(_re.match(r"^[a-zA-Z]:\\", path)) and not _leads_to_network(path)


def roots_for(env: object) -> list[Path]:
    """Noah's places for this Ace: home folders + every folder in ``config/paths.yaml``."""
    extra: list[str] = []
    config_dir = getattr(env, "config_dir", None)
    if config_dir is not None:
        try:
            data = yaml.safe_load((Path(config_dir) / "paths.yaml").read_text("utf-8")) or {}
            extra = [str(v) for k, v in data.items() if isinstance(v, str) and k != "vault_backup"]
        except (OSError, ValueError, AttributeError, yaml.YAMLError):
            extra = []
    return default_roots(Path.home(), extra)


def _score(name: str, query: str, words: list[str]) -> int:
    stem = Path(name).stem if "." in name else name
    if normalize(name) == query or normalize(stem) == query:
        return 3
    if normalize(stem).startswith(query) and len(query) >= 3:
        return 2
    low = name.casefold()
    if words and all(w in low for w in words):
        return 1
    return 0


def _entries(listing: Iterable[os.DirEntry[str]], broken: list[bool]) -> Iterable[os.DirEntry[str]]:
    """The folder's entries one by one; a read error ends just this folder and marks the search incomplete
    (Codex 27.11.: Ace must never call a match „unique“ after a folder he could not read)."""
    iterator = iter(listing)
    while True:
        try:
            yield next(iterator)
        except StopIteration:
            return
        except OSError:
            broken.append(True)
            return


def search(
    query: str,
    roots: Iterable[Path],
    *,
    kind: str = "egal",  # egal | ordner | datei
    limit: int = 15,
    max_entries: int = MAX_ENTRIES,
    max_seconds: float = MAX_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[Hit], bool]:
    """Best matches for ``query`` below ``roots`` (breadth first, links never followed). Returns (hits,
    complete) — ``complete`` is False when the entry or time budget ran out before every place was seen."""
    q = normalize(query)
    words = _words(query)
    if len(q) < 2:
        return [], True
    deadline = clock() + max_seconds
    states = [(Path(os.path.abspath(r)), root_state(Path(r))) for r in roots]  # one spelling per place (r8)
    queue: deque[tuple[Path, int]] = deque((r, 0) for r, state in states if state == "ok")
    seen_roots: set[str] = set()
    hits: dict[str, Hit] = {}
    for root, _ in list(queue):
        score = _score(root.name, q, words) if kind in ("egal", "ordner") else 0
        try:
            if score and root.is_dir() and not root.is_symlink():
                hits.setdefault(str(root).casefold(), Hit(str(root), True, root.stat().st_mtime, score))
        except OSError:
            continue
    count = 0
    complete = not any(state == "unreadable" for _, state in states)
    broken: list[bool] = []
    while queue:
        folder, depth = queue.popleft()
        key = str(folder).casefold()
        if key in seen_roots:
            continue
        seen_roots.add(key)
        if count > max_entries or clock() > deadline:
            complete = False
            break
        try:
            listing = os.scandir(folder)
        except OSError:
            complete = False
            continue
        with listing:
            for entry in _entries(listing, broken):
                count += 1
                if count > max_entries or clock() > deadline:
                    complete = False
                    queue.clear()
                    break
                try:
                    if entry.is_symlink() or entry.is_junction():
                        continue  # never walk or offer a link: it can point anywhere (also a network share)
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    complete = False
                    continue
                name = entry.name
                if is_dir and (name.casefold() in _SKIP or name.startswith(".")):
                    continue
                score = _score(name, q, words)
                if score and (kind == "egal" or (kind == "ordner") == is_dir):
                    try:
                        modified = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        modified = 0.0
                    hits.setdefault(entry.path.casefold(), Hit(entry.path, is_dir, modified, score))
                if is_dir and depth + 1 < MAX_DEPTH:
                    queue.append((Path(entry.path), depth + 1))
                elif is_dir:
                    complete = False  # deeper than the search goes
    if broken:
        complete = False
    ranked = sorted(hits.values(), key=lambda h: (-h.score, -h.modified))
    return ranked[:limit], complete
