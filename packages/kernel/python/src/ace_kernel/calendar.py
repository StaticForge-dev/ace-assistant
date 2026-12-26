"""Ace's own calendar (PLAN §1 "Ace führt eigenen", §14 Kalender & Erinnerungen, M6a).

Events, reminders and timers in one table, all times stored in UTC. It lives in the kernel so the PC can run
it today and the core takes it over once the VPS exists (M5d) — same code, same database schema.

* A reminder is **claimed** in the same transaction that selects it, so two schedulers (PC + core during the
  move) never announce it at the same time.
* It counts as done only after ``confirm`` — i.e. after at least one channel really delivered it. A claim
  that is never confirmed (crash, every channel down, "Ace stopp" mid-way) is claimable again after
  ``CLAIM_LEASE``: a reminder may come twice after a crash, but it is never lost (Codex review 2026-09-24).
* A reminder that is overdue because the PC was off still fires, marked ``late`` — never silently dropped.
* Cancelled entries never fire.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from .clock import Clock, from_wire, system_clock, to_wire
from .db import Database

Kind = Literal["event", "reminder", "timer"]
#: A reminder more than this overdue is announced as late ("Das hätte ich um 10 Uhr sagen sollen").
LATE_AFTER = timedelta(minutes=2)
#: A claim that was not confirmed within this time is taken to have failed and may be claimed again.
CLAIM_LEASE = timedelta(minutes=2)
#: At most this many entries wait to be announced — all of them fit into one mirror to the core (M5d); a new
#: one beyond it is refused with a German reason, never dropped silently later.
MAX_PENDING = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS calendar (
    id           TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    title        TEXT NOT NULL,
    starts_at    TEXT NOT NULL,
    remind_at    TEXT,
    created_by   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    fired_at     TEXT,
    cancelled_at TEXT,
    announced_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_calendar_remind ON calendar(remind_at);
CREATE INDEX IF NOT EXISTS idx_calendar_starts ON calendar(starts_at);
"""


@dataclass(frozen=True)
class Entry:
    id: str
    kind: Kind
    title: str
    starts_at: datetime
    remind_at: datetime | None


@dataclass(frozen=True)
class Due:
    entry: Entry
    late: bool


def _entry(row) -> Entry:  # noqa: ANN001 — sqlite3.Row
    return Entry(
        id=row["id"],
        kind=row["kind"],
        title=row["title"],
        starts_at=from_wire(row["starts_at"]),
        remind_at=from_wire(row["remind_at"]) if row["remind_at"] else None,
    )


class Calendar:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Databases from before 2026-09-24 have no ``announced_at``: everything that already fired there
        was announced, so it is marked as such — otherwise every old reminder would come back once."""
        with self._db.transaction() as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(calendar)").fetchall()}
            if "announced_at" not in columns:
                conn.execute("ALTER TABLE calendar ADD COLUMN announced_at TEXT")
                conn.execute("UPDATE calendar SET announced_at=fired_at WHERE fired_at IS NOT NULL")

    def _add(self, kind: Kind, title: str, starts_at: datetime, remind_at: datetime | None, by: str) -> Entry:
        title = title.strip()
        if not title or len(title) > 300:
            raise ValueError("Titel fehlt oder ist zu lang")
        if starts_at.tzinfo is None or (remind_at is not None and remind_at.tzinfo is None):
            raise ValueError("Zeit ohne Zeitzone")  # never guess: a naive time is a bug upstream
        entry_id = f"cal-{uuid4().hex[:12]}"
        with self._db.transaction() as conn:
            if remind_at is not None:
                waiting = conn.execute(
                    "SELECT COUNT(*) AS n FROM calendar WHERE remind_at IS NOT NULL AND announced_at IS NULL"
                    " AND cancelled_at IS NULL"
                ).fetchone()["n"]
                if waiting >= MAX_PENDING:
                    raise ValueError(f"Zu viele offene Erinnerungen ({MAX_PENDING}) — erst ältere erledigen")
            conn.execute(
                "INSERT INTO calendar (id, kind, title, starts_at, remind_at, created_by, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    entry_id,
                    kind,
                    title,
                    to_wire(starts_at),
                    to_wire(remind_at) if remind_at else None,
                    by,
                    to_wire(self._clock()),
                ),
            )
        return Entry(entry_id, kind, title, starts_at, remind_at)

    def add_event(
        self, title: str, starts_at: datetime, *, remind_before: timedelta | None = None, by: str = "noah"
    ) -> Entry:
        # in UTC: wall-clock subtraction across a DST change would put „1 h vorher“ AT the event (Codex 25.01)
        remind = starts_at.astimezone(UTC) - remind_before if remind_before is not None else None
        return self._add("event", title, starts_at, remind, by)

    def add_reminder(self, title: str, at: datetime, *, by: str = "noah") -> Entry:
        return self._add("reminder", title, at, at, by)

    def add_timer(self, minutes: float, *, title: str = "Timer", by: str = "noah") -> Entry:
        if not 0 < minutes <= 24 * 60:
            raise ValueError("Timer zwischen einer Minute und 24 Stunden")
        at = self._clock() + timedelta(minutes=minutes)
        return self._add("timer", title, at, at, by)

    def cancel(self, entry_id: str) -> bool:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE calendar SET cancelled_at=? WHERE id=?"
                " AND cancelled_at IS NULL AND announced_at IS NULL",
                (to_wire(self._clock()), entry_id),
            )
            return cursor.rowcount > 0

    def claim_due(self) -> list[Due]:
        """Everything whose reminder time has come and that nobody is announcing right now (claimed
        atomically). Call ``confirm`` once a channel delivered it; unconfirmed claims return after the
        lease."""
        now = self._clock()
        with self._db.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM calendar WHERE remind_at IS NOT NULL AND remind_at <= ?"
                " AND announced_at IS NULL AND cancelled_at IS NULL"
                " AND (fired_at IS NULL OR fired_at <= ?) ORDER BY remind_at",
                (to_wire(now), to_wire(now - CLAIM_LEASE)),
            ).fetchall()
            for row in rows:
                conn.execute("UPDATE calendar SET fired_at=? WHERE id=?", (to_wire(now), row["id"]))
        return [Due(_entry(row), late=now - from_wire(row["remind_at"]) > LATE_AFTER) for row in rows]

    def confirm(self, entry_id: str) -> None:
        """At least one channel delivered this reminder — now it is done for good."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE calendar SET announced_at=? WHERE id=? AND announced_at IS NULL",
                (to_wire(self._clock()), entry_id),
            )

    def still_open(self, entry_id: str) -> bool:
        """Not cancelled and not announced yet (right before announcing a claimed entry)."""
        rows = self._db.query(
            "SELECT 1 FROM calendar WHERE id = ? AND cancelled_at IS NULL AND announced_at IS NULL",
            (entry_id,),
        )
        return bool(rows)

    def pending(self, limit: int = MAX_PENDING) -> list[Entry]:
        """Everything that will still be announced (not announced, not cancelled), soonest first — what the
        PC mirrors to the core (M5d) so a reminder set by voice comes by Telegram while the PC is off."""
        rows = self._db.query(
            "SELECT * FROM calendar WHERE remind_at IS NOT NULL AND announced_at IS NULL"
            " AND cancelled_at IS NULL ORDER BY remind_at, id LIMIT ?",
            (limit,),
        )
        return [_entry(row) for row in rows]

    def between(self, start: datetime, end: datetime) -> list[Entry]:
        """Events and reminders starting in [start, end) — for the HUD calendar and the briefings."""
        rows = self._db.query(
            "SELECT * FROM calendar WHERE starts_at >= ? AND starts_at < ? AND cancelled_at IS NULL"
            " AND kind != 'timer' ORDER BY starts_at",
            (to_wire(start), to_wire(end)),
        )
        return [_entry(row) for row in rows]

    def next_due_at(self) -> datetime | None:
        """When the scheduler has to wake up next (None = nothing pending)."""
        rows = self._db.query(
            "SELECT MIN(CASE WHEN fired_at IS NULL THEN remind_at END) AS fresh, MIN(fired_at) AS claimed"
            " FROM calendar WHERE remind_at IS NOT NULL AND announced_at IS NULL AND cancelled_at IS NULL"
        )
        # a new reminder is due at its time; an unconfirmed claim comes back when its lease runs out
        candidates = [from_wire(rows[0]["fresh"])] if rows[0]["fresh"] else []
        if rows[0]["claimed"]:
            candidates.append(from_wire(rows[0]["claimed"]) + CLAIM_LEASE)
        return min(candidates) if candidates else None
