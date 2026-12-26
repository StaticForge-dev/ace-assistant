"""Known open targets (apps and sites) from ``config/apps.yaml``, indexed by their spoken form.

Nothing is hard-coded: the reflex knows what Noah put into ``apps.yaml`` (``apps`` keys and their
``aliases``, ``sites`` keys) and, since 2026-09-24, every program installed on the PC (the app index cache
of ``apps.open``: Start menu + shortcuts) — Noah: "öffne dies und das, er soll alles Mögliche öffnen können".
Every spoken form maps back to what ``apps.open`` takes as ``target``: the config key, or the installed
program's display name.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .correct import normalize

#: From this similarity on a target counts as recognised. High on purpose: starting a wrongly guessed
#: program is more annoying than handing the sentence to the brain once.
FUZZY_CUTOFF = 0.8
INSTALLED_CUTOFF = 0.88
_NOT_BY_VOICE = re.compile(
    r"uninstall|deinstall|entfern|passw|kennw|credential|anmeldeinformation|tresor|bitwarden|keepass|1password"
    r"|lastpass|dashlane|enpass|nordpass|proton\s*pass|remote|quick\s*assist|remotehilfe|teamviewer|anydesk"
    r"|rustdesk|splashtop|parsec|chrome\s*remote|regedit|registr|sicherheitsrichtlinie|gruppenrichtlinie|gpedit"
    r"|secpol|security\s*configuration|firewall|defender|windows-sicherheit|recovery|wiederherstellung|bitlocker",
    re.I,
)


def restricted(*names: str) -> bool:
    """Is any of these (display name, path, AppID) a program Ace never opens without an apps.yaml entry?"""
    return any(name and _NOT_BY_VOICE.search(str(name)) for name in names)


def _spoken_forms(name: str) -> set[str]:
    """``task-manager`` → {"task manager", "taskmanager"}; ``youtube`` → {"youtube"}."""
    spoken = normalize(name)
    return {spoken, spoken.replace(" ", "")} - {""}


def _index(entries: Iterable[tuple[str, Iterable[str]]]) -> dict[str, str]:
    index: dict[str, str] = {}
    for key, names in entries:
        for name in (key, *names):
            for form in _spoken_forms(str(name)):
                index.setdefault(form, key)  # first definition wins; a later alias never steals a key
    return index


def _program(target: str) -> str:
    """ "Task Manager" and "Task-Manager" are the same program to ``apps.open``."""
    return re.sub(r"[\W_]+", "", target.casefold())


def _installed_index(names: Iterable[str]) -> dict[str, str]:
    """Spoken form → display name of an installed program. A program is also known by the first words of
    its name when no other program starts the same ("Epic Games Launcher" → "epic games", "epic";
    "Microsoft Edge"/"Microsoft Store" → no "microsoft")."""
    names = sorted({n for n in names if n and not _NOT_BY_VOICE.search(n)}, key=str.casefold)
    index = _index((name, ()) for name in names)
    prefixes: dict[str, set[str]] = {}
    for name in names:
        words = normalize(name).split()
        for end in range(1, len(words)):
            prefix = " ".join(words[:end])
            if len(prefix) >= 3:
                prefixes.setdefault(prefix, set()).add(normalize(name))
    for prefix, owners in prefixes.items():
        if len(owners) == 1:
            owner = next(iter(owners))
            for form in _spoken_forms(prefix):
                index.setdefault(form, index[owner])
    return index


@dataclass(frozen=True)
class Targets:
    """Spoken form → ``apps.open`` target, for sites, configured apps and installed programs (in that
    order of preference)."""

    sites: Mapping[str, str]
    apps: Mapping[str, str]
    installed: Mapping[str, str] = field(default_factory=dict)
    folders: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, apps_config: Mapping[str, Any], installed: Iterable[str] = ()) -> Targets:
        apps = apps_config.get("apps") or {}
        sites = apps_config.get("sites") or {}
        folders = apps_config.get("folders") or {}
        return cls(
            sites=_index((str(key), ()) for key in sites),
            apps=_index(
                (str(key), (spec or {}).get("aliases") or () if isinstance(spec, dict) else ())
                for key, spec in apps.items()
            ),
            installed=_installed_index(installed),
            folders=_index(
                (str(key), (spec or {}).get("aliases") or () if isinstance(spec, dict) else ())
                for key, spec in folders.items()
            ),
        )

    def resolve_folder(self, phrase: str) -> str | None:
        """Folder key for "clipcutter" when Noah said "Ordner" or "im Explorer": the named folder wins over
        the app of the same name ("öffne den ClipCutter-Ordner" must not start ClipCutter)."""
        if not phrase:
            return None
        for form in (
            phrase,
            f"{phrase} ordner",
            phrase.replace(" ", ""),
            f"{phrase.replace(' ', '')} ordner",
        ):
            if form in self.folders:
                return self.folders[form]
        hits = difflib.get_close_matches(f"{phrase} ordner", list(self.folders), n=len(self.folders) or 1,
                                         cutoff=FUZZY_CUTOFF)  # fmt: skip
        if hits and len({self.folders[hit] for hit in hits}) == 1:
            return self.folders[hits[0]]
        return None

    def resolve(self, phrase: str, *, sites_only: bool = False) -> str | None:
        """Config key for a normalised target phrase, or ``None``.

        Order: exact site → exact app → exact installed → fuzzy in the same order. Exact always beats
        fuzzy, so "tradingview" opens the app and is not pulled to the fuzzy-close site "tradingview-web";
        between equally good matches the site wins, because "öffne youtube" usually means the page.
        """
        if not phrase:
            return None
        pools = (
            ((self.sites, FUZZY_CUTOFF),)
            if sites_only
            else (
                (self.sites, FUZZY_CUTOFF),
                (self.apps, FUZZY_CUTOFF),
                (self.folders, FUZZY_CUTOFF),
                (self.installed, INSTALLED_CUTOFF),
            )
        )
        for pool, _ in pools:
            if phrase in pool:
                return pool[phrase]
        for pool, cutoff in pools:
            # ALL forms above the cutoff: two spellings of one program must not hide a competitor (Codex)
            hits = difflib.get_close_matches(phrase, list(pool), n=max(1, len(pool)), cutoff=cutoff)
            if not hits:
                continue
            # two DIFFERENT programs are about equally close ("… 2022" / "… 2026"): never guess
            if len({_program(pool[hit]) for hit in hits}) > 1:
                return None
            return pool[hits[0]]
        return None
