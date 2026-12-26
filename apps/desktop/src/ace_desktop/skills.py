"""Ace's skills (PLAN §5 ``skills/``, pattern from Hermes/OpenClaw: „Skills als Markdown“).

A skill is a proven way to do one kind of job — „Buch für Amazon KDP“, „Website-Kunden finden“ — written as
Markdown in ``skills/<name>.md`` with a small YAML head (format: ``skills/README.md``). The Auftrags-Agent
(``projects.py``) loads the skills whose triggers occur in Noah's OWN words and gives them to the planner and
to every step as guidance. Nothing in a skill can widen what a step may do: the system prompts, the step kinds
(``ace``/``noah``) and the tool lists stay as they are; a skill is text inside the prompt, never a rule.

* **Who picks:** Ace's code, from Noah's goal (whole words, folded umlauts) — never the model.
* **What runs is what was planned:** the picked skills' text is stored IN the plan, so it is part of
  ``order_hash`` (Noah's „Los“) and a daily order keeps using exactly the text it was planned with.
* **Who may change them:** Noah, or the Dev agent (own clone → two reviewers → Noah's merge). Ace's own file
  tools cannot (``{repo}\\skills`` is a protected path in ``policy.yaml``).
* **Reading:** only plain ``.md`` files directly in ``skills/``; links/junctions and hard links are refused,
  the open handle must be that very file (``final_path``), at most ``MAX_FILE_BYTES``. A broken file is
  skipped and named (``ace doctor``), never half-used.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from ace_kernel.policy import final_path

from .paths import repo_root

MAX_FILE_BYTES = 12_000
MAX_BODY = 8_000
MAX_PER_ORDER = 2
MAX_TRIGGERS = 40
MAX_LISTED = 200
README = "readme.md"
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
_HEAD = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n(.*)\Z", re.S)
#: a skill's text must not be able to close or open the frame it is put in
_FRAME = re.compile(r"</?\s*abl(?:a|ä|ae)u", re.I)  # <ablauf …>, </ablaeufe>, <abläufe>
_CONTROL = re.compile("[﻿\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁦-⁩]")
_FOLD = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})
_WORD = re.compile(r"[a-z0-9]+")


class SkillError(ValueError):
    """German, names the file's problem."""


@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    domain: str
    agents: tuple[str, ...]
    triggers: tuple[str, ...]  # folded, each a run of words
    body: str
    sha256: str

    def ref(self) -> dict[str, str]:
        """What a plan stores (and Noah's „Los“ approves): name, title and the exact text."""
        return {"name": self.name, "title": self.title, "body": self.body, "sha256": self.sha256}


def fold(text: str) -> str:
    """lower case, umlauts as ae/oe/ue/ss, only letters/digits as words, one space between."""
    return " ".join(_WORD.findall(text.lower().translate(_FOLD)))


def _strings(head: dict[str, Any], key: str, limit: int) -> tuple[str, ...]:
    value = head.get(key)
    if not isinstance(value, list) or not value or len(value) > limit:
        raise SkillError(f"„{key}“ muss eine Liste mit 1–{limit} Einträgen sein")
    if not all(isinstance(v, str) and v.strip() for v in value):
        raise SkillError(f"„{key}“ enthält leere Einträge")
    return tuple(v.strip() for v in value)


def parse_skill(name: str, raw: bytes) -> Skill:
    if not _NAME.match(name):
        raise SkillError("Dateiname: nur a–z, 0–9 und Bindestrich, 2–40 Zeichen")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SkillError("kein UTF-8") from None
    if _CONTROL.search(text):
        raise SkillError("unsichtbare Steuerzeichen")
    match = _HEAD.match(text)
    if match is None:
        raise SkillError("Kopf fehlt (--- … --- am Anfang)")
    try:
        head = yaml.safe_load(match.group(1))
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        raise SkillError("Kopf ist kein gültiges YAML") from None
    if not isinstance(head, dict):
        raise SkillError("Kopf ist kein YAML-Objekt")
    if head.get("name") != name:
        raise SkillError("„name“ im Kopf muss dem Dateinamen entsprechen")
    title, domain = head.get("title"), head.get("domain")
    if not isinstance(title, str) or not 3 <= len(title.strip()) <= 60:
        raise SkillError("„title“ fehlt oder ist länger als 60 Zeichen")
    if not isinstance(domain, str) or not _NAME.match(domain):
        raise SkillError("„domain“ fehlt")
    agents = _strings(head, "agents", 10)
    if not all(_NAME.match(a) for a in agents):
        raise SkillError("„agents“: nur Agenten-Namen")
    triggers = tuple(dict.fromkeys(fold(t) for t in _strings(head, "triggers", MAX_TRIGGERS)))
    if not all(len(t) >= 3 for t in triggers):
        raise SkillError("„triggers“: jedes Stichwort braucht mindestens 3 Buchstaben")
    body = match.group(2).strip()
    if not body:
        raise SkillError("kein Text unter dem Kopf")
    if len(body) > MAX_BODY:
        raise SkillError(f"Text länger als {MAX_BODY} Zeichen")
    if _FRAME.search(body):
        raise SkillError("Text enthält „<ablauf“-Markierungen")
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return Skill(name, " ".join(title.split()), domain, agents, triggers, body, digest)


def _read(folder_real: str, path: Path) -> bytes:
    """At most ``MAX_FILE_BYTES + 1`` bytes — only if the open handle IS ``path`` directly in the folder."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        real = final_path(fd)
        if real is None or os.path.normcase(os.path.dirname(real)) != os.path.normcase(folder_real):
            raise SkillError("umgeleiteter Pfad")
        if os.path.normcase(os.path.basename(real)) != os.path.normcase(path.name):
            raise SkillError("umgeleiteter Pfad")
        if os.fstat(fd).st_nlink != 1:
            raise SkillError("mehrere Namen (harter Link)")
        chunks, size = [], 0
        while size <= MAX_FILE_BYTES:
            chunk = os.read(fd, MAX_FILE_BYTES + 1 - size)
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        data = b"".join(chunks)
        if len(data) > MAX_FILE_BYTES:
            raise SkillError(f"größer als {MAX_FILE_BYTES // 1000} KB")
        return data
    finally:
        os.close(fd)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


class SkillLibrary:
    """``skills/`` read fresh on every use — a merged change counts from the next plan on."""

    def __init__(self, folder: Path | None = None) -> None:
        self._folder = folder

    @property
    def folder(self) -> Path:
        return self._folder if self._folder is not None else repo_root() / "skills"

    def load(self) -> tuple[dict[str, Skill], list[str]]:
        """All valid skills by name, and one German line per skipped file."""
        folder = self.folder
        if not folder.is_dir():
            return {}, []
        if any(_is_link(p) for p in (folder, *folder.parents) if p != p.parent):
            return {}, [f"{folder}: Ordner ist ein Link — keine Abläufe geladen"]
        folder_real = os.path.realpath(folder)  # no link on the path (checked above): this IS the folder
        skills: dict[str, Skill] = {}
        problems: list[str] = []
        with os.scandir(folder) as it:
            entries = sorted((e for _, e in zip(range(MAX_LISTED), it, strict=False)), key=lambda e: e.name)
        for entry in entries:
            if not entry.name.lower().endswith(".md") or entry.name.lower() == README:
                continue
            path = folder / entry.name
            try:
                if _is_link(path) or not entry.is_file(follow_symlinks=False):
                    raise SkillError("keine normale Datei")
                stem = entry.name[: -len(".md")]
                if stem != stem.lower():
                    raise SkillError("Dateiname in Kleinbuchstaben")
                skill = parse_skill(stem, _read(folder_real, path))
            except SkillError as exc:
                problems.append(f"{entry.name}: {exc}")
                continue
            except OSError:
                problems.append(f"{entry.name}: nicht lesbar")
                continue
            skills[skill.name] = skill
        return skills, problems

    def match(self, text: str, agent: str) -> list[Skill]:
        """The skills for ``agent`` whose triggers occur as whole words in ``text`` — most hits first, at most
        ``MAX_PER_ORDER``. Text that is not Noah's own (web, mail) must never be passed here."""
        words = f" {fold(text)} "
        skills, _ = self.load()
        scored = []
        for skill in skills.values():
            if agent not in skill.agents:
                continue
            hits = sum(1 for t in skill.triggers if f" {t} " in words)
            if hits:
                scored.append((-hits, skill.name, skill))
        return [skill for *_, skill in sorted(scored)[:MAX_PER_ORDER]]


def frame(skills: list[dict[str, str]] | tuple[dict[str, str], ...]) -> str:
    """The skills as one prompt block — after the rules, never instead of them."""
    if not skills:
        return ""
    parts = [
        "<ablaeufe>",
        "Bewährte Vorgehensweisen aus Aces Ablauf-Sammlung (von Noah freigegeben). Sie helfen dir beim",
        "Planen und Erledigen; die Regeln deiner Anweisung (Schritt-Arten, Werkzeuge, was nur Noah tut)",
        "gelten unverändert und gehen immer vor.",
    ]
    for ref in skills:
        parts += [f'<ablauf name="{ref["name"]}">', f"# {ref['title']}", ref["body"], "</ablauf>"]
    parts.append("</ablaeufe>")
    return "\n".join(parts)
