"""Where Ace could not do what Noah wanted — measured, not reported (Noah 2026-11-27: „ich will nicht bei
jeder Kleinigkeit sagen müssen, er hat dafür kein Werkzeug“).

Read only from what Ace already keeps on this PC: Noah's last sentences (``data/heard.jsonl``) and Ace's last
answers (``data/said.jsonl``, both local, gitignored, nothing in Privat-Modus). An answer that says Ace could
not (no tool, unknown name, failed, not understood …) becomes one gap, paired with the sentence of Noah's
that came right before it. Nothing is sent anywhere and the voice loop writes nothing new.

Shown in the System window (``system_item``) and for dev sessions: ``uv run python -m ace_desktop.gaps``.
"""

from __future__ import annotations

import bisect
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DAYS = 7
_GAP = re.compile(
    r"kann ich (?:dir )?(?:gerade |leider |noch |hier |so )*nicht"
    r"|kein(?:e|en)? (?:passendes? )?werkzeug|habe? ich keinen zugriff|keinen zugriff"
    r"|kenne ich nicht|ich kenne „|finde ich weder|nicht installiert|ist es installiert"
    r"|ist fehlgeschlagen|ist schiefgegangen|hat nicht geklappt|ließ sich nicht|liess sich nicht"
    r"|nicht verstanden|hab ich nicht ganz verstanden|kein fenster gefunden|kein fenster „"
    r"|keine suchliste|nichts gefunden|nicht belegen|weiß ich nicht genau|ohne zu raten"
    r"|fehlt mir gerade|das kommt noch|kann ich noch nicht",
    re.I,
)
_BROKEN = re.compile(
    r"AKTION\s*\{|\{\s*\"name\"\s*:"
    r"|\b(?:was|ob|wie|wenn|dass|hat|will|meint|möchte) Noah\b"
    r"|\bNoah (?:meint|will|möchte|hat|wollte|sagt)\b",
    re.I,
)
#: placeholders Ace keeps instead of business words — never a gap by themselves
_PLACEHOLDER = re.compile(r"^\(Antwort (?:mit Geschäftsdaten|über das Claude-Abo)", re.I)


@dataclass(frozen=True)
class Gap:
    ts: datetime
    heard: str
    said: str


def is_gap(text: str) -> bool:
    text = str(text or "")
    return bool(text) and not _PLACEHOLDER.match(text) and bool(_GAP.search(text) or _BROKEN.search(text))


def _read(path: Path) -> list[tuple[datetime, str]]:
    rows: list[tuple[datetime, str]] = []
    try:
        lines = path.read_text("utf-8", errors="replace").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            item = json.loads(line)
            when = datetime.fromisoformat(str(item["ts"]))
        except (ValueError, KeyError, TypeError):
            continue  # a torn line never breaks the list
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        rows.append((when, str(item.get("text") or "")))
    rows.sort(key=lambda row: row[0])
    return rows


def find(data: Path, *, now: datetime | None = None, days: int = DAYS) -> list[Gap]:
    """The gaps of the last ``days`` days, newest first."""
    since = (now or datetime.now(UTC)) - timedelta(days=days)
    heard = _read(data / "heard.jsonl")
    stamps = [when for when, _ in heard]
    gaps: list[Gap] = []
    for when, text in _read(data / "said.jsonl"):
        if when < since or not is_gap(text):
            continue
        i = bisect.bisect_right(stamps, when) - 1
        before = heard[i][1] if i >= 0 and when - heard[i][0] <= timedelta(minutes=2) else ""
        gaps.append(Gap(when, before, text))
    return list(reversed(gaps))


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def system_item(data: Path, now: datetime | None = None) -> dict[str, Any]:
    """The System window's line „Was Ace nicht konnte“ — count of 7 days + the newest one."""
    found = find(data, now=now)
    if not found:
        detail = f"nichts in {DAYS} Tagen"
    else:
        last = found[0]
        heard = f"„{_short(last.heard, 80)}“ → " if last.heard else ""
        detail = f"{len(found)} in {DAYS} Tagen — zuletzt: {heard}„{_short(last.said, 120)}“"
    return {
        "id": "sys-gaps",
        "title": "Was Ace nicht konnte",
        "detail": detail[:300],
        "chip": {"label": str(len(found)), "tone": "warn" if found else "ok"},
    }


def report(gaps: Iterable[Gap]) -> str:
    lines = []
    for gap in gaps:
        stamp = gap.ts.astimezone().strftime("%d.%m. %H:%M")
        lines.append(f"{stamp}  Noah: „{_short(gap.heard, 160)}“\n        Ace:  „{_short(gap.said, 200)}“")
    return "\n".join(lines) or f"Keine Lücken in {DAYS} Tagen."


def main(argv: list[str] | None = None) -> int:
    from .paths import data_dir  # noqa: PLC0415 — only for the CLI

    days = int(argv[0]) if argv and argv[0].isdigit() else DAYS
    print(report(find(data_dir(), days=days)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
