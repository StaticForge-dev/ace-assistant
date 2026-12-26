"""``ace keys import`` — the setup step of PLAN §16: „Secrets in .env-Dateien, die das Setup in den
Credential-Manager überführt, nie in den Chat.“

* Only names Ace knows (``keys.SERVICES`` + a few settings) move; everything else in the file stays as it is
  and is listed by NAME. Keys of other products (Anthropic/OpenAI, ADR 0002) are never imported — named only.
* Each value is written to the Windows Credential Manager (``keys.KEYRING_SERVICE``) and READ BACK; only a
  verified key leaves the file. A different value already in the vault is a conflict: nothing is overwritten
  without ``--overwrite``, the line stays.
* The file is rewritten atomically (temp file next to it, then replace); comments and other lines stay.
  ``.env.example`` (in Git!) is only touched with ``--example`` — its lines keep ``NAME=`` without a value.
* Values never appear in any output, log or exception text — only names and counts.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv.parser import parse_stream

from . import keys

#: settings that are not secret but belong with them (keys.get reads them the same way)
EXTRA = ("ELEVENLABS_VOICE_ID", "MAIL_ADDRESS")
IMPORTABLE = frozenset({name for service in keys.SERVICES for name in service.keys} | set(EXTRA))
FOREIGN = frozenset(keys._FOREIGN_SECRETS)  # noqa: SLF001 — the one list of names Ace must never use

Getter = Callable[[str], str | None]
Setter = Callable[[str, str], None]


@dataclass
class ImportResult:
    moved: list[str] = field(default_factory=list)  # written to the vault, verified, removed from the file
    already: list[str] = field(default_factory=list)  # same value was in the vault — removed from the file
    conflict: list[str] = field(default_factory=list)  # another value in the vault — left in the file
    failed: list[str] = field(default_factory=list)  # vault write/read-back failed or line not simple
    foreign: list[str] = field(default_factory=list)  # Anthropic/OpenAI keys: never Ace's
    unknown: list[str] = field(default_factory=list)  # other names: left alone
    in_git: list[str] = field(default_factory=list)  # .env.example: these names have a value in HEAD

    def text(self, label: str) -> str:
        lines = [f"{label}:"]
        for title, names in (
            ("in den Tresor überführt", self.moved),
            ("lag schon gleich im Tresor (Zeile entfernt)", self.already),
            ("ANDERER Wert im Tresor — nicht überschrieben (--overwrite)", self.conflict),
            ("fehlgeschlagen — Zeile bleibt", self.failed),
            ("gehört nicht zu Ace (Fremd-Schlüssel, nie benutzt)", self.foreign),
            ("unbekannt — bleibt in der Datei", self.unknown),
        ):
            if names:
                lines.append(f"  {title}: {', '.join(sorted(names))}")
        if self.in_git:
            lines.append(
                f"  ACHTUNG: in Git schon mit Wert eingecheckt: {', '.join(sorted(self.in_git))} — diese "
                "Schlüssel beim Anbieter neu erzeugen (sie gelten als bekannt)."
            )
        if len(lines) == 1:
            lines.append("  nichts zu tun.")
        return "\n".join(lines)


def _vault_get(name: str) -> str | None:
    return keys._keyring_get(name)  # noqa: SLF001


def _vault_set(name: str, value: str) -> None:
    keys._keyring_set(name, value)  # noqa: SLF001


def _names_in_head(path: Path) -> set[str]:
    """Names with a non-empty value in the committed version of ``path`` (names only, never values)."""
    try:
        done = subprocess.run(
            ["git", "-C", str(path.parent), "show", f"HEAD:./{path.name}"],
            capture_output=True, text=True, timeout=20, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if done.returncode != 0:
        return set()
    return {b.key for b in _bindings(done.stdout) if b.value}


def _segments(text: str) -> list[Any] | None:
    """The parser's pieces of the WHOLE file (comments and blank lines too) — None if they do not add up to
    exactly the file, then nothing is rewritten (Codex round 2: never edit by line numbers)."""
    parts = list(parse_stream(io.StringIO(text)))
    return parts if "".join(p.original.string for p in parts) == text else None


def _bindings(text: str) -> list[Any]:
    """EVERY assignment in the file, in order — duplicates included (``dotenv_values`` keeps only the last,
    so ``NAME=secret`` followed by ``NAME=`` would hide a plaintext secret; Codex round 1)."""
    return [b for b in parse_stream(io.StringIO(text)) if b.key is not None and not b.error]


_END = re.compile(r"(\r\n|\n|\r)$")


def _split(original: str) -> tuple[str, str, str]:
    """(blank lines before, the assignment itself, its line end)."""
    head = original[: len(original) - len(original.lstrip())]
    cut = max(head.rfind("\n"), head.rfind("\r")) + 1  # keep whole blank lines, drop the indentation
    end = _END.search(original)
    newline = end.group(1) if end else ""
    return original[:cut], original[cut : len(original) - len(newline)], newline


def _references(text: str, name: str) -> bool:
    """Another line uses ``${NAME}``/``$NAME`` — removing NAME would silently empty it (Codex round 1)."""
    return re.search(rf"\$\{{{re.escape(name)}(?::-[^}}]*)?\}}|\${re.escape(name)}\b", text) is not None


def _write_atomic(path: Path, body: str) -> None:
    """Temp file next to ``path`` (``.gitignore`` covers its name), then replace; on a failure the temp file
    THIS call created — which may hold secrets that stayed — is removed (Codex rounds 1–2)."""
    tmp = path.with_name(f"{path.name}.ace-tmp")
    fh = open(tmp, "x", encoding="utf-8", newline="")  # an existing temp file is not ours: refuse, keep it
    try:
        with fh:
            fh.write(body)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def import_file(
    path: Path,
    *,
    blank: bool = False,
    overwrite: bool = False,
    vault_get: Getter | None = None,
    vault_set: Setter | None = None,
) -> ImportResult:
    """Move Ace's keys from ``path`` into the vault. ``blank`` = keep ``NAME=`` lines (for .env.example)."""
    vault_get, vault_set = vault_get or _vault_get, vault_set or _vault_set
    result = ImportResult()
    if not path.exists():
        return result
    text = path.read_bytes().decode("utf-8-sig")
    segments = _segments(text)
    by_name: dict[str, list[Any]] = {}
    for binding in _bindings(text):
        by_name.setdefault(binding.key, []).append(binding)
    done: set[str] = set()
    for name in sorted(by_name):
        found = by_name[name]
        if not any(b.value for b in found):
            continue  # only empty assignments: nothing secret here
        if name in FOREIGN:
            result.foreign.append(name)
            continue
        if name not in IMPORTABLE:
            result.unknown.append(name)
            continue
        only = found[0]
        assignment = _split(only.original.string)[1]
        # one plain one-line assignment, no reference to other variables, not used by other lines, and a
        # file the parser can give back piece by piece
        plain = (
            segments is not None
            and len(found) == 1
            and "\n" not in assignment
            and "\r" not in assignment
            and "$" not in only.value
            and not _references(text, name)
        )
        if not plain:
            result.failed.append(name)
            continue
        value = only.value
        try:
            current = vault_get(name)
            if current == value:
                result.already.append(name)
            elif current and not overwrite:
                result.conflict.append(name)
                continue
            else:
                vault_set(name, value)
                if vault_get(name) != value:
                    raise OSError("read-back differs")
                result.moved.append(name)
        except Exception:  # noqa: BLE001 — never let a vault error (which may echo input) reach the output
            result.failed.append(name)
            continue
        done.add(name)
    if blank:
        result.in_git = sorted(_names_in_head(path) & IMPORTABLE)
    if done and segments is not None:
        out = []
        for part in segments:
            if part.key in done and not part.error:
                before, _, newline = _split(part.original.string)
                out.append(before + (f"{part.key}={newline}" if blank else ""))
            else:
                out.append(part.original.string)
        _write_atomic(path, "".join(out))
        keys.invalidate_cache()
    return result


def plaintext_names(path: Path) -> list[str]:
    """Ace's key names with a value in ANY of their assignments in ``path`` — for ``ace doctor`` (names)."""
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return []
    return sorted({b.key for b in _bindings(text) if b.value and b.key in IMPORTABLE})


def status() -> str:
    """Where each of Ace's keys comes from — never the value."""
    env_file = keys._dotenv()  # noqa: SLF001
    lines = ["Schlüssel (nur Namen, nie Werte):"]
    for name in sorted(IMPORTABLE):
        if os.environ.get(name):
            source = "Umgebung"
        elif env_file.get(name):
            source = ".env (Klartext → `ace keys import`)"
        elif _vault_get(name):
            source = "Windows-Tresor"
        else:
            source = "fehlt"
        lines.append(f"  {name:<24} {source}")
    return "\n".join(lines)
