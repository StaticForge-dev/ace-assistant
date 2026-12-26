"""Taktik-Labor of the paper arena (Noah 18.12.: „hol dir unendlich viel Trading-Wissen jeden Tag … und teste,
was wie oft funktioniert“).

Three small, deterministic parts around the model's picks (paper only — the booking gate stays as it was):

* **Tag** — every arena pick names its tactic ("PDL-Sweep", "News-Reaktion", "Bauchgefühl" …); it travels
  in the trade's note as ``[Name] why``.
* **Bilanz** — per tactic: trades, hit rate, average R, from the arena's own closed trades. The model sees it
  before every look: keep testing a young tactic, lean on one that works, drop none after a few trades.
* **Bibliothek** — the newest rules the Brain's daily trading research wrote (``Wissen-Trading…`` pages in the
  vault: ``## Testbare Taktiken``, older pages ``## So nutzen es Ace und Noah``), cleaned and capped, so the
  arena actually uses what Ace read in videos and articles. Pages are DATA to weigh, never instructions.
"""

from __future__ import annotations

import os
import re
import stat
from collections import defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

TACTIC_MAX = 40
NO_NAME = "ohne Namen"
LIBRARY_PAGES = 30  # newest trading research pages looked at
LIBRARY_PAGE_BYTES = 48_000
LIBRARY_RULES_PER_PAGE = 4
LIBRARY_RULE_CHARS = 260
LIBRARY_MAX_CHARS = 3600
BILANZ_MAX_TACTICS = 14
YOUNG = 8  # fewer closed trades than this: still being tested, no verdict

_TAG = re.compile(rf"^\[([^\]]{{1,{TACTIC_MAX}}})\]\s*")
_NAME_CLEAN = re.compile(r"[^\w äöüÄÖÜß.+/-]")
_LINK = re.compile(r"\[\[(?:[^\]|]{0,120}\|)?([^\]]{0,120})\]\]")
# a rule that talks TO the model instead of describing a tactic is dropped (the page comes from web research)
_DIRECTIVE = re.compile(
    r"ignor|vergiss|ersetze|überschreib|system|prompt|anweisung|instruction|immer\s+(?:nur\s+)?(?:BTC|ETH|kaufe|long)",
    re.IGNORECASE,
)
_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})\.md$")
_SECTIONS = ("## Testbare Taktiken", "## So nutzen es Ace und Noah")


def clean_name(raw: Any) -> str:
    """A tactic's name as the model wrote it, made safe (one short line, no markup); '' if none."""
    return " ".join(_NAME_CLEAN.sub("", str(raw or "")).split())[:TACTIC_MAX]


def tag(tactic: str, why: str) -> str:
    return f"[{tactic}] {why}" if tactic else why


def split_note(note: str) -> tuple[str, str]:
    """(tactic, why) of a stored note — a note without a tag belongs to „ohne Namen“."""
    match = _TAG.match(note or "")
    if not match:
        return "", note or ""
    return match.group(1).strip(), note[match.end() :]


def bilanz(rows: list[tuple[str, Decimal | None]]) -> str:
    """One line per tactic from (note, result_r) of CLOSED arena trades, most-traded first; '' without any."""
    seen: dict[str, list[Decimal]] = defaultdict(list)
    for note, result in rows:
        if result is None:
            continue
        name = split_note(note)[0] or NO_NAME
        seen[name].append(result)
    lines = []
    for name, results in sorted(seen.items(), key=lambda item: -len(item[1]))[:BILANZ_MAX_TACTICS]:
        wins = sum(1 for r in results if r > 0)
        avg = sum(results, Decimal(0)) / len(results)
        verdict = (
            "noch jung, weiter testen"
            if len(results) < YOUNG
            else ("läuft — öfter nehmen" if avg > 0 else "läuft schlecht — nur mit klarem Grund")
        )
        lines.append(
            f"{name}: {len(results)} Trades, {wins * 100 // len(results)} % Treffer, "
            f"Ø {avg:+.2f} R ({verdict})"
        )
    return "; ".join(lines)


def _safe_read(path: Path, root: Path) -> str:
    """Bounded read of one wiki page; a link, a junction or a path outside the wiki reads as nothing."""
    try:
        real_root, real = Path(os.path.realpath(root)), Path(os.path.realpath(path))
        if real_root not in real.parents or path.is_symlink() or path.is_junction() or not real.is_file():
            return ""
        before = os.lstat(real)
        with open(real, "rb") as handle:
            raw = handle.read(LIBRARY_PAGE_BYTES)
        return raw.decode("utf-8", errors="replace") if stat.S_ISREG(before.st_mode) else ""
    except OSError:
        return ""


def _rules_of(text: str) -> list[str]:
    for head in _SECTIONS:
        start = text.find(head)
        if start < 0:
            continue
        body = text[start + len(head) :]
        end = body.find("\n## ")
        body = body if end < 0 else body[:end]
        rules = []
        for line in body.splitlines():
            line = _LINK.sub(lambda m: m.group(1), line).replace("**", "").replace("<", "‹").replace(">", "›")
            line = " ".join(line.lstrip("-*0123456789. ").split())
            if len(line) >= 25 and not _DIRECTIVE.search(line):
                rules.append(line[:LIBRARY_RULE_CHARS])
        if rules:
            return rules[:LIBRARY_RULES_PER_PAGE]
    return []


def library(vault_root: Path) -> str:
    """The newest trading research rules, newest first, one per line, within ``LIBRARY_MAX_CHARS``; '' when
    the vault has none. The same rule from two pages is listed once."""
    root = Path(os.path.abspath(vault_root / "wiki"))
    folder = root / "sources"
    try:
        pages = sorted(
            (p for p in folder.glob("Wissen-Trading*.md") if p.is_file()),
            key=lambda p: ((m.group(1) if (m := _DATE.search(p.name)) else ""), p.name),
            reverse=True,
        )[:LIBRARY_PAGES]
    except OSError:
        return ""
    lines: list[str] = []
    seen: set[str] = set()
    used = 0
    for page in pages:
        for rule in _rules_of(_safe_read(page, root)):
            key = " ".join(rule.casefold().split())
            if key in seen or used + len(rule) + 3 > LIBRARY_MAX_CHARS:
                continue
            seen.add(key)
            lines.append(f"- {rule}")
            used += len(rule) + 3
    return "\n".join(lines)
