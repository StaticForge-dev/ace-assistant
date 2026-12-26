"""Long-term memory with provenance (PLAN §14): facts, preferences, routines, corrections.

Every entry records where it came from, so a fact Ace read on a website is never mistaken for
something Noah said. This is the source of truth; the search by meaning (sqlite-vec) is a derived index
on the PC (``ace_desktop/memory_search.py``).
"""

from __future__ import annotations

from typing import Any

from .clock import Clock, system_clock, to_wire
from .db import Database

KINDS = ("fact", "preference", "routine", "correction")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory (
    key        TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    value      TEXT NOT NULL,
    source     TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class MemoryStore:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)

    def remember(self, key: str, value: str, kind: str = "fact", source: str = "noah") -> None:
        if kind not in KINDS:
            raise ValueError(f"unbekannte Art {kind!r}")
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO memory (key, kind, value, source, created_at, updated_at) VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, value=excluded.value,"
                " source=excluded.source, updated_at=excluded.updated_at",
                (key, kind, value, source, now, now),
            )

    def replace(self, key: str, revision: str, new_key: str, value: str) -> str:
        """Change ONE entry's words in one transaction: only while it is still exactly the shown revision
        (``updated_at``), never onto another existing entry; kind, source and creation stay. Returns "ok",
        "gone", "changed" or "exists" (Codex review 2026-10-12)."""
        now = to_wire(self._clock())
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM memory WHERE key=?", (key,)).fetchone()
            if row is None:
                return "gone"
            if row["updated_at"] != revision:
                return "changed"
            if new_key == key:
                conn.execute("UPDATE memory SET value=?, updated_at=? WHERE key=?", (value, now, key))
                return "ok"
            if conn.execute("SELECT 1 FROM memory WHERE key=?", (new_key,)).fetchone() is not None:
                return "exists"
            conn.execute(
                "INSERT INTO memory (key, kind, value, source, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                (new_key, row["kind"], value, row["source"], row["created_at"], now),
            )
            conn.execute("DELETE FROM memory WHERE key=?", (key,))
            return "ok"

    def forget_revision(self, key: str, revision: str) -> bool:
        """Delete ONE entry only while it is still exactly the shown revision (a stale form never deletes a
        changed or re-created entry — Codex review 2026-10-12)."""
        with self._db.transaction() as conn:
            return (
                conn.execute("DELETE FROM memory WHERE key=? AND updated_at=?", (key, revision)).rowcount > 0
            )

    def forget(self, key: str) -> bool:
        with self._db.transaction() as conn:
            return conn.execute("DELETE FROM memory WHERE key=?", (key,)).rowcount > 0

    def get(self, key: str) -> dict[str, Any] | None:
        rows = self._db.query("SELECT * FROM memory WHERE key=?", (key,))
        return dict(rows[0]) if rows else None

    def items(self, kind: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if kind is None:
            rows = self._db.query("SELECT * FROM memory ORDER BY updated_at DESC LIMIT ?", (limit,))
        else:
            rows = self._db.query(
                "SELECT * FROM memory WHERE kind=? ORDER BY updated_at DESC LIMIT ?", (kind, limit)
            )
        return [dict(row) for row in rows]

    def search(self, text: str, limit: int = 20) -> list[dict[str, Any]]:
        pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = self._db.query(
            "SELECT * FROM memory WHERE key LIKE ? ESCAPE '\\' OR value LIKE ? ESCAPE '\\'"
            " ORDER BY updated_at DESC LIMIT ?",
            (pattern, pattern, limit),
        )
        return [dict(row) for row in rows]
