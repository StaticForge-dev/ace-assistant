"""Noahs Shop-Blocker (PLAN §14: „Noahs Blocker (Payments, Digital-Downloads-App, Gewerbe, Rechtstexte) → Ace
erinnert daran“).

Only Noah can clear them (accounts, money, legal): Ace never does them, it reminds. The list lives in
``config/shopify.yaml`` under ``blockers`` (Noah edits it); which ones are done lives in Ace's database —
„Shop-Blocker erledigt: Gewerbe“ (``shop.blocker_done``) or the button in the Shop window. Open blockers are
shown at the top of the Shop window and named in the Monday morning briefing (not every day — no nagging).
A broken list is said, never guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml
from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.db import Database

_ID = re.compile(r"^[a-z0-9][a-z0-9-]{2,29}$")  # 3–30: what „Shop-Blocker erledigt: <id>“ understands
MAX_BLOCKERS = 12
_SCHEMA = """
CREATE TABLE IF NOT EXISTS shop_blockers (id TEXT PRIMARY KEY, done_at TEXT NOT NULL);
"""


class BlockerError(RuntimeError):
    """German, for Noah."""


@dataclass(frozen=True)
class Blocker:
    id: str
    text: str


def load_blockers(path: Path) -> tuple[list[Blocker], str]:
    """(blockers, problem): problem is "" when the list is fine; broken → no blockers + the reason."""
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except (OSError, yaml.YAMLError, ValueError):
        return [], "shopify.yaml nicht lesbar"
    if not isinstance(data, dict):
        return [], "shopify.yaml ist kein YAML-Objekt"
    if "blockers" not in data:
        return [], ""  # no list at all: nothing to remind of
    raw = data["blockers"]
    if not isinstance(raw, list) or len(raw) > MAX_BLOCKERS:
        return [], "„blockers“ in shopify.yaml ist keine Liste (höchstens 12)"
    out: list[Blocker] = []
    for item in raw:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("text"), str)
        ):
            return [], "„blockers“: jeder Eintrag braucht id + text"
        bid, text = item["id"].strip(), " ".join(item["text"].split())
        if not _ID.match(bid) or not 3 <= len(text) <= 120 or any(b.id == bid for b in out):
            return [], f"„blockers“: Eintrag „{bid[:30]}“ ungültig oder doppelt"
        out.append(Blocker(bid, text))
    return out, ""


class BlockerStore:
    def __init__(self, db: Database, path: Path, clock: Clock = system_clock) -> None:
        self._db = db
        db.script(_SCHEMA)
        self._path = path
        self._clock = clock

    def blockers(self) -> tuple[list[Blocker], str]:
        return load_blockers(self._path)

    def done_ids(self) -> set[str]:
        return {row["id"] for row in self._db.query("SELECT id FROM shop_blockers")}

    def open(self) -> list[Blocker]:
        blockers, _ = self.blockers()
        done = self.done_ids()
        return [b for b in blockers if b.id not in done]

    def find(self, said: str) -> Blocker:
        """A blocker by its id or a word of its text („gewerbe“, „rechtstexte“) — exactly one, else asked."""
        key = " ".join(said.lower().split())
        blockers, problem = self.blockers()
        if problem:
            raise BlockerError(problem)
        hits = [b for b in blockers if b.id == key] or [
            b for b in blockers if key and (key in b.id or key in b.text.lower())
        ]
        if len(hits) != 1:
            names = ", ".join(b.id for b in blockers) or "keine"
            raise BlockerError(f"Welchen Blocker meinst du? Es gibt: {names}.")
        return hits[0]

    def mark_done(self, said: str) -> str:
        blocker = self.find(said)
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO shop_blockers (id, done_at) VALUES (?, ?)",
                (blocker.id, to_wire(self._clock())),
            )
        left = len(self.open())
        rest = f"Noch offen: {left}." if left else "Damit ist keiner mehr offen."
        return f"„{blocker.text}“ ist erledigt. {rest}"

    def reopen(self, said: str) -> str:
        blocker = self.find(said)
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM shop_blockers WHERE id = ?", (blocker.id,))
        return f"„{blocker.text}“ ist wieder offen."

    def summary(self) -> str:
        blockers, problem = self.blockers()
        if problem:
            return f"Die Blocker-Liste ist kaputt: {problem}."
        items = self.open()
        if not items:
            return "Keine Shop-Blocker offen." if blockers else "Keine Shop-Blocker eingetragen."
        return "Im Shop noch offen: " + "; ".join(b.text for b in items) + "."

    def window_items(self) -> list[dict[str, object]]:
        blockers, problem = self.blockers()
        if problem:
            return [{"id": "blockers-broken", "title": "Shop-Blocker: Liste kaputt", "detail": problem,
                     "chip": {"label": "Fehler", "tone": "error"}}]  # fmt: skip
        return [
            {
                "id": f"blocker-{b.id}",
                "title": f"Noch zu tun (du): {b.text}",
                "detail": f"Erledigt? Sag „Shop-Blocker erledigt: {b.id}“.",
                "chip": {"label": "offen", "tone": "warn"},
            }
            for b in self.open()
        ]
