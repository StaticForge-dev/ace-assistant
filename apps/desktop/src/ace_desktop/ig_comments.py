"""Instagram comments by polling (PLAN §14 „Instagram: … Kommentare per Polling“; DMs = Phase 2).

Every 15 minutes the comments of Noah's newest posts (``social_stats.InstagramStats``) are compared with what
Ace already knows (table ``ig_comments``); new ones make one quiet HUD note with their NUMBER — the texts are
other people's words (hostile data): they are shown only in the window „Instagram-Kommentare“, never spoken,
never handed to a model, never answered automatically. Only comments WRITTEN after the last good poll count
as new: the first poll, an older post moving up into the newest ten (Noah deleted one) and a comment without
a date only fill the window. Not connected → nothing happens.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from loguru import logger

from .brain_keeper import BERLIN
from .social_stats import StatsError

POSTS = 10  # the newest posts whose comments are watched
OVERLAP = timedelta(minutes=2)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS ig_comments (
    id TEXT PRIMARY KEY, media_id TEXT NOT NULL, username TEXT NOT NULL, text TEXT NOT NULL,
    written_at TEXT, seen_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ig_comment_polls (polled_at TEXT NOT NULL);
"""


class CommentWatch:
    def __init__(self, *, db: Database, instagram: Any, clock: Clock = system_clock) -> None:
        self._db = db
        self._instagram = instagram
        self._clock = clock
        db.script(_SCHEMA)

    def connected(self) -> bool:
        return self._instagram is not None and self._instagram.connected()

    def poll(self, go: Callable[[], bool]) -> int:
        """How many comments were written since the last good poll (0 on the first one: it only learns)."""
        if not self.connected() or not go():
            return 0
        started = self._clock()  # a comment written while this poll runs counts in the next one
        last = self._last_poll()
        found = []
        media, more = self._instagram.media(POSTS, pages=5)
        if more and len(media) < POSTS:  # never a baseline over part of the posts (old comments as „new“)
            raise StatsError("Instagram-Beiträge: zu viele kurze Seiten")
        for medium in media[:POSTS]:
            if not go():
                return 0  # nothing stored: the next poll sees the same comments as new again
            found += self._instagram.comments(medium.id)
        known = {r["id"] for r in self._db.query("SELECT id FROM ig_comments")}
        fresh = [c for c in found if c.id not in known]
        now = to_wire(self._clock())
        if not go():  # the kill switch may have come during the last request
            return 0
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM ig_comment_polls")  # one row: the last good poll
            conn.execute("INSERT INTO ig_comment_polls (polled_at) VALUES (?)", (to_wire(started),))
            if fresh:
                conn.executemany(
                    "INSERT OR IGNORE INTO ig_comments (id, media_id, username, text, written_at, seen_at)"
                    " VALUES (?,?,?,?,?,?)",
                    [(c.id, c.media_id, c.username, c.text, to_wire(c.when) if c.when else None, now)
                     for c in fresh],
                )  # fmt: skip
        if last is None:
            return 0
        # the mark overlaps (whole-second API times, clocks apart); known ids keep it from counting twice
        return sum(1 for c in fresh if c.when is not None and c.when >= last - OVERLAP)

    def _last_poll(self) -> datetime | None:
        rows = self._db.query("SELECT MAX(polled_at) AS at FROM ig_comment_polls")
        return from_wire(rows[0]["at"]) if rows and rows[0]["at"] else None

    def window(self, limit: int = 50) -> dict[str, Any]:
        rows = self._db.query(
            "SELECT * FROM ig_comments ORDER BY COALESCE(written_at, seen_at) DESC LIMIT ?", (limit,)
        )
        items = []
        for row in rows:
            when = row["written_at"] or row["seen_at"]
            items.append(
                {
                    "id": f"igc-{row['id']}"[:128],
                    "title": f"@{row['username']}"[:200],
                    "detail": (row["text"] or "(ohne Text)")[:500],
                    "chip": {"label": _short(when), "tone": "neutral"},
                }
            )
        last = self._last_poll()
        if not self.connected():
            empty = "Instagram nicht verbunden (Schlüssel in .env)."
        else:  # a broken token must not look like a quiet account
            empty = "Noch keine Kommentare." if last is not None else "Noch kein Abruf gelungen."
        return {
            "id": "app-ig-comments",
            "type": "list",
            "title": f"Instagram-Kommentare (deine {POSTS} neuesten Posts)"
            + (f" — Stand {_short(to_wire(last))}" if last else ""),
            "workspace": "content",
            "monitor": "os",
            "data": {"items": items, "empty_text": empty},
            "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
        }


def _short(wire: str) -> str:
    try:
        return from_wire(wire).astimezone(BERLIN).strftime("%d.%m. %H:%M")
    except (TypeError, ValueError):
        return "?"


class CommentClock:
    """Polls every ``interval_s``; new comments → one quiet HUD note with the number (never the texts)."""

    def __init__(
        self,
        watch: CommentWatch,
        *,
        killswitch: Any,
        quiet: Callable[[str], Awaitable[Any]] | None = None,
        interval_s: float = 900.0,
    ) -> None:
        self._watch = watch
        self._kill = killswitch
        self._quiet = quiet
        self._interval = interval_s
        self._stop = asyncio.Event()

    async def round(self) -> None:
        if self._kill.is_set():
            return
        try:
            if not self._watch.connected():  # a broken key lookup must not end the clock (Codex 27.14)
                return
            fresh = await asyncio.to_thread(
                self._watch.poll, lambda: not self._stop.is_set() and not self._kill.is_set()
            )
        except Exception as exc:  # noqa: BLE001 — Instagram down: next round
            logger.warning(f"Instagram-Kommentare nicht abgerufen: {type(exc).__name__}: {str(exc)[:120]}")
            return
        if fresh and self._quiet is not None and not self._kill.is_set():
            word = "neuer Kommentar" if fresh == 1 else "neue Kommentare"
            try:
                await self._quiet(f"Instagram: {fresh} {word} — Fenster „Instagram-Kommentare“.")
            except Exception as exc:  # noqa: BLE001 — the HUD may be closed
                logger.warning(f"Kommentar-Hinweis nicht zugestellt: {exc}")

    async def run(self) -> None:
        while not self._stop.is_set():
            await self.round()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._interval)

    def stop(self) -> None:
        self._stop.set()
