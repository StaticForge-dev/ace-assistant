"""The Brain-Snapshot allowlist (``config/brain_snapshot.yaml``, protected) — read by BOTH sides (M5).

The PC uses it to pick pages; the core uses the very same rules to classify every page it receives on its own
(Codex review 2026-10-16): a page no rule names is refused, and a page can never come in weaker than its rule.
So a tampered or buggy PC side cannot turn the Trading-Plan into ``public``.

* Matching is case-insensitive (Windows: ``concepts/X.md`` and ``CONCEPTS/x.md`` are one file) and never
  recursive: the folder must match exactly, ``*`` only inside the file name.
* A page matched by several rules gets the strictest of ALL their classes — ``latest`` only limits which
  files are picked, never which class applies.
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import DATA_CLASSES
from .taint import strictest_class

_KEYS = {"glob", "class", "latest"}


class SnapshotConfigError(ValueError):
    """``config/brain_snapshot.yaml`` is missing or broken — then no snapshot is built or accepted."""


@dataclass(frozen=True)
class Entry:
    folder: str  # relative to wiki/, e.g. "concepts" ("" = wiki/ itself)
    pattern: str  # file name pattern, e.g. "Video-Trends-*.md"
    data_class: str
    latest: int | None = None

    def matches(self, rel: str) -> bool:
        folder, _, name = canonical(rel).rpartition("/")
        return folder == self.folder.lower() and fnmatch.fnmatchcase(name, self.pattern.lower())


@dataclass(frozen=True)
class SnapshotRules:
    entries: tuple[Entry, ...]
    max_page_bytes: int
    max_pages: int

    def classify(self, rel: str) -> str | None:
        """The strictest class of every rule that names ``rel`` (relative to wiki/), or None = not allowed."""
        found: str | None = None
        for entry in self.entries:
            if entry.matches(rel):
                found = entry.data_class if found is None else strictest_class(found, entry.data_class)
        return found


def canonical(rel: str) -> str:
    """One spelling per file (case-insensitive file systems)."""
    return rel.replace("\\", "/").lower()


def valid_rel(rel: str) -> bool:
    """A plain relative path below wiki/: no '..', no drive or stream (':'), no control characters."""
    parts = rel.split("/")
    return (
        bool(rel)
        and len(rel) <= 300
        and "\\" not in rel
        and ":" not in rel
        and all(p not in ("", ".", "..") for p in parts)
        and all(ord(c) >= 32 for c in rel)
    )


def load_rules(path: Path) -> SnapshotRules:
    try:
        raw = yaml.safe_load(path.read_text("utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SnapshotConfigError(f"{path.name} nicht lesbar") from exc
    if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("pages"), list):
        raise SnapshotConfigError(f"{path.name}: version 1 und eine Liste pages erwartet")
    max_bytes, max_pages = raw.get("max_page_bytes"), raw.get("max_pages")
    if type(max_bytes) is not int or not 1 <= max_bytes <= 1_000_000:
        raise SnapshotConfigError("max_page_bytes: ganze Zahl 1–1.000.000")
    if type(max_pages) is not int or not 1 <= max_pages <= 500:
        raise SnapshotConfigError("max_pages: ganze Zahl 1–500")
    entries = []
    for item in raw["pages"]:
        if not isinstance(item, dict) or set(item) - _KEYS or not {"glob", "class"} <= set(item):
            raise SnapshotConfigError(f"Eintrag unverständlich: {item!r}")
        glob, data_class, latest = item["glob"], item["class"], item.get("latest")
        if not isinstance(glob, str) or not glob.startswith("wiki/"):
            raise SnapshotConfigError(f"nur Seiten aus wiki/: {glob!r}")
        rel = glob.removeprefix("wiki/")
        folder, _, pattern = rel.rpartition("/")
        if (
            not valid_rel(rel)
            or "*" in folder
            or "?" in folder
            or "[" in folder
            or "**" in rel
            or not pattern
        ):
            raise SnapshotConfigError(f"Pfad nicht erlaubt: {glob!r}")
        if data_class not in DATA_CLASSES:
            raise SnapshotConfigError(f"Datenklasse unbekannt: {data_class!r}")
        if latest is not None and (type(latest) is not int or not 1 <= latest <= 50):
            raise SnapshotConfigError("latest: ganze Zahl 1–50")
        entries.append(Entry(folder, pattern, data_class, latest))
    return SnapshotRules(tuple(entries), max_bytes, max_pages)
