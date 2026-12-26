"""Makro-Radar, first part.

The economic calendar comes from the free Forex Factory week feed (``nfs.faireconomy.media``). What that
feed is and is not decides the rules here:

* **No published terms** (ADR 0002): best effort, at most one attempt per ``min_interval`` (default 60 min,
  floor 15), conditional (ETag / Last-Modified), exponential backoff on errors. The attempt is RESERVED in the
  database before any network I/O (one writer at a time), so two callers — the tool and the warning clock —
  can never fetch together, and a crash mid-fetch still counts as an attempt. There is no "force".
* **Only what is known in advance**: time, currency, impact, consensus forecast, previous value. The feed
  has **no actual value** — Ace never claims one from here. Actual values come later from the official
  release adapters (BLS, BEA, Fed …; PLAN §14 T+0). Everything Ace says from it is attributed ("laut Forex
  Factory").
* **Every entry is checked** before it is stored: a list of dicts, known impact levels, a three-letter
  currency, an ISO date WITH offset, short strings; every control / format / bidi character is removed.
  A body that is not such a list is an error — nothing in the feed is ever executed or read out as an order.
* **The feed is the truth for the period it covers**: an event missing from a successful fetch (cancelled,
  moved, renamed) is marked withdrawn — never listed, never announced; it comes back if the feed brings
  it back.
* **Warnings once per release time** (all events at the same moment are ONE warning): the whole group is
  claimed in one transaction with a fencing token, delivery is recorded per channel (a retry after the lease
  only reaches the channels that did not get it), and a group whose time has come is dropped, never announced
  late. The consensus is snapshotted at the claim (PLAN §14 "Konsens … gespeichert bei T-60").
  Limits, said openly: a crash between a channel's send and its record repeats that one channel; and with more
  than one warning clock on the same database (Ace runs ONE, in the voice server) a clock suspended for longer
  than the lease between its ownership check and its send could repeat a channel — the channels have no
  receipts that could rule it out.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import re
import secrets
import time
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database

USER_AGENT = "Ace/2.0 (persoenlicher Assistent; Wirtschaftskalender)"
FF_WEEK_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
MAX_BYTES = 2_000_000
MAX_EVENTS = 2_000
IMPACTS = ("Low", "Medium", "High", "Holiday", "Non-Economic")
_CURRENCY = re.compile(r"^(?:[A-Z]{3}|ALL)$")
#: Unicode categories that never belong in a spoken title: controls (C0/C1), format (bidi overrides,
#: zero-width), private use, surrogates, line/paragraph separators.
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Co", "Cs", "Zl", "Zp"})
#: A claimed warning without an end for this long counts as abandoned; the next caller takes it over.
CLAIM_LEASE = timedelta(minutes=2)
MIN_INTERVAL_FLOOR = timedelta(minutes=15)
#: Forex Factory's week runs Sunday to Saturday in New York time.
FEED_TZ = ZoneInfo("America/New_York")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS macro_feed2 (
    url           TEXT PRIMARY KEY,
    etag          TEXT,
    last_modified TEXT,
    attempt_at    TEXT,
    last_ok_at    TEXT,
    ok            INTEGER NOT NULL DEFAULT 1,
    failures      INTEGER NOT NULL DEFAULT 0,
    retry_at      TEXT,
    last_error    TEXT,
    cover_start   TEXT,
    cover_end     TEXT
);
CREATE TABLE IF NOT EXISTS macro_events2 (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    country       TEXT NOT NULL,
    at            TEXT NOT NULL,
    impact        TEXT NOT NULL,
    forecast      TEXT NOT NULL,
    previous      TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    withdrawn_at  TEXT
);
CREATE INDEX IF NOT EXISTS macro_events2_at ON macro_events2 (at);
CREATE TABLE IF NOT EXISTS macro_snapshots (
    event_id  TEXT NOT NULL,
    kind      TEXT NOT NULL,
    taken_at  TEXT NOT NULL,
    forecast  TEXT NOT NULL,
    previous  TEXT NOT NULL,
    PRIMARY KEY (event_id, kind)
);
CREATE TABLE IF NOT EXISTS macro_groups (
    key          TEXT PRIMARY KEY,
    at           TEXT NOT NULL,
    status       TEXT NOT NULL,
    token        TEXT NOT NULL,
    claimed_at   TEXT NOT NULL,
    ended_at     TEXT
);
CREATE INDEX IF NOT EXISTS macro_groups_at ON macro_groups (at);
CREATE TABLE IF NOT EXISTS macro_group_events (
    key       TEXT NOT NULL,
    event_id  TEXT NOT NULL,
    announced INTEGER NOT NULL DEFAULT 0,
    sent      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, event_id)
);
CREATE TABLE IF NOT EXISTS macro_deliveries (
    key          TEXT NOT NULL,
    channel      TEXT NOT NULL,
    delivered_at TEXT NOT NULL,
    certain      INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (key, channel)
);
"""
_OLD_TABLES = ("macro_feed", "macro_events", "macro_alerts")


# --- configuration ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class MacroConfig:
    url: str = FF_WEEK_URL
    min_interval: timedelta = timedelta(minutes=60)
    max_backoff: timedelta = timedelta(hours=6)
    timeout_s: float = 10.0
    currencies: tuple[str, ...] = ("USD", "EUR")
    impacts: tuple[str, ...] = ("High",)
    alert_before: timedelta = timedelta(minutes=60)
    keep: timedelta = timedelta(days=60)
    quiet: timedelta = timedelta(minutes=15)
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("Europe/Berlin"))


def _number(data: dict[str, object], key: str, default: float, low: float, high: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ValueError(key)
    return min(high, max(low, float(value)))


def _names(data: dict[str, object], key: str, default: tuple[str, ...]) -> list[str]:
    value = data.get(key, list(default))
    if not isinstance(value, list | tuple) or not all(isinstance(item, str) for item in value):
        raise ValueError(key)
    return list(value)


def load_macro_config(path: Path) -> MacroConfig | None:
    """``config/macro.yaml``. Missing, empty, broken, of the wrong shape or not ``enabled: true``-able → None:
    no macro tools, no clock — a half-read config never runs with guessed values."""
    try:
        data = yaml.safe_load(Path(path).read_text("utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None  # empty file, a list, a bare value: not a config
    enabled = data.get("enabled", True)
    if not isinstance(enabled, bool) or not enabled:
        return None  # "false" as text is no "on" — only a real true/false counts
    try:
        url = data.get("url", FF_WEEK_URL)
        if not isinstance(url, str) or not url.startswith("https://"):
            return None  # a plain-http or file URL is not a calendar source
        try:
            tz = ZoneInfo(str(data.get("timezone", "Europe/Berlin")))
        except Exception:
            tz = ZoneInfo("Europe/Berlin")
        currencies = tuple(
            c.upper() for c in _names(data, "currencies", ("USD", "EUR")) if _CURRENCY.match(c.upper())
        )
        impacts = tuple(i for i in _names(data, "impacts", ("High",)) if i in IMPACTS)
        return MacroConfig(
            url=url,
            # never more often than the source allows (2 per 5 min) — 15 min is the floor, whatever the file
            min_interval=timedelta(minutes=_number(data, "min_interval_minutes", 60, 15, 24 * 60)),
            max_backoff=timedelta(minutes=_number(data, "max_backoff_minutes", 360, 15, 24 * 60)),
            timeout_s=_number(data, "timeout_seconds", 10, 1, 60),
            currencies=currencies or ("USD", "EUR"),
            impacts=impacts or ("High",),
            alert_before=timedelta(minutes=_number(data, "alert_minutes_before", 60, 1, 24 * 60)),
            keep=timedelta(days=_number(data, "keep_days", 60, 1, 3650)),
            quiet=timedelta(minutes=_number(data, "no_new_positions_minutes", 15, 0, 240)),
            tz=tz,
        )
    except (TypeError, ValueError, OverflowError):
        return None


# --- the feed -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MacroEvent:
    id: str
    title: str
    country: str
    at: datetime  # UTC
    impact: str
    forecast: str = ""
    previous: str = ""


def _clean(value: object, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(" " if unicodedata.category(ch) in _UNSAFE_CATEGORIES else ch for ch in value)
    text = " ".join(text.split())
    return text if len(text) <= limit else None


def event_id(country: str, title: str, at: datetime) -> str:
    return hashlib.sha256(f"{country}|{title}|{to_wire(at)}".encode()).hexdigest()[:16]


def parse_calendar(body: bytes) -> tuple[MacroEvent, ...]:
    """The feed → checked events. A body that is not a JSON list of objects raises ``ValueError``; single
    malformed entries are dropped (they are the feed's problem, not a reason to lose the whole week)."""
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError("kein Kalender (keine Liste)")
    if len(data) > MAX_EVENTS:
        raise ValueError(f"mehr als {MAX_EVENTS} Termine")
    events: dict[str, MacroEvent] = {}
    for raw in data:
        if not isinstance(raw, dict):
            continue
        title = _clean(raw.get("title"), 200)
        country = _clean(raw.get("country"), 3)
        impact = _clean(raw.get("impact"), 20)
        forecast = _clean(raw.get("forecast") or "", 32)
        previous = _clean(raw.get("previous") or "", 32)
        stamp = raw.get("date")
        if not title or not country or not _CURRENCY.match(country) or impact not in IMPACTS:
            continue
        if forecast is None or previous is None or not isinstance(stamp, str) or len(stamp) > 40:
            continue
        try:
            moment = datetime.fromisoformat(stamp)
        except ValueError:
            continue
        if moment.tzinfo is None:
            continue  # without an offset the time is a guess — and a warning at a guessed time is wrong
        at = moment.astimezone(UTC)
        ident = event_id(country, title, at)
        events[ident] = MacroEvent(ident, title, country, at, impact, forecast, previous)
    if (
        data and not events
    ):  # an error object in a list is no empty week: nothing may be withdrawn (Codex 24.14)
        raise ValueError("keine gültigen Termine")
    return tuple(sorted(events.values(), key=lambda e: (e.at, e.country, e.title)))


@dataclass(frozen=True)
class Fetched:
    events: tuple[MacroEvent, ...] = ()
    changed: bool = True
    etag: str | None = None
    last_modified: str | None = None
    error: str | None = None


def fetch_calendar(
    url: str, *, etag: str | None = None, last_modified: str | None = None, timeout_s: float = 10.0
) -> Fetched:
    """One conditional request. Every failure comes back as ``error``, never as an exception."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    request = urllib.request.Request(url, headers=headers)  # noqa: S310 — https checked at load
    deadline = time.monotonic() + timeout_s * 3
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
            chunks: list[bytes] = []
            size = 0
            while chunk := response.read(64 * 1024):
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_BYTES:
                    return Fetched(error=f"Kalender größer als {MAX_BYTES // 1_000_000} MB")
                if time.monotonic() > deadline:
                    return Fetched(error="zu langsam — Abruf abgebrochen")
            return Fetched(
                events=parse_calendar(b"".join(chunks)),
                etag=response.headers.get("ETag"),
                last_modified=response.headers.get("Last-Modified"),
            )
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            return Fetched(changed=False, etag=etag, last_modified=last_modified)
        return Fetched(error=f"HTTP {exc.code}")
    except (ValueError, UnicodeDecodeError) as exc:
        return Fetched(error=f"unlesbar ({str(exc)[:120]})")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return Fetched(error=f"nicht erreichbar ({str(getattr(exc, 'reason', exc))[:120]})")
    except http.client.HTTPException as exc:
        return Fetched(error=f"kaputte Antwort ({type(exc).__name__})")


# --- store ----------------------------------------------------------------------------------------


def _event(row: object) -> MacroEvent:  # noqa: ANN001 — sqlite3.Row
    return MacroEvent(
        id=row["id"],  # type: ignore[index]
        title=row["title"],  # type: ignore[index]
        country=row["country"],  # type: ignore[index]
        at=from_wire(row["at"]),  # type: ignore[index]
        impact=row["impact"],  # type: ignore[index]
        forecast=row["forecast"],  # type: ignore[index]
        previous=row["previous"],  # type: ignore[index]
    )


@dataclass(frozen=True)
class Health:
    ok: bool
    detail: str = ""
    #: the last SUCCESSFUL fetch — what "Stand" means (a failed attempt does not make old data newer)
    last_ok_at: datetime | None = None


#: a group the other side (PC or core) warned about — its members count as announced here too (M5d)
ELSEWHERE = "elsewhere"


@dataclass(frozen=True)
class Claim:
    """One release time (or a follow-up for events added later) Ace may warn about — with the token that
    proves it is still this caller's."""

    key: str
    token: str
    at: datetime
    events: tuple[MacroEvent, ...]


def feed_week(moment: datetime) -> tuple[datetime, datetime]:
    """The Forex Factory week that holds ``moment``: Sunday 00:00 to the next Sunday 00:00, New York time
    (summer/winter time included), returned in UTC."""
    local = moment.astimezone(FEED_TZ)
    sunday = local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=(local.weekday() + 1) % 7
    )
    following = (sunday.replace(tzinfo=None) + timedelta(days=7)).replace(tzinfo=FEED_TZ)
    return sunday.astimezone(UTC), following.astimezone(UTC)


_EPOCH = "1970-01-01T00:00:00.000Z"


class MacroStore:
    def __init__(self, db: Database) -> None:
        self._db = db
        with db.transaction() as conn:
            for table in _OLD_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")  # noqa: S608 — fixed names
        db.script(_SCHEMA)

    # -- fetching: reserved BEFORE the network ---------------------------------------------------------

    def reserve_fetch(self, url: str, *, now: datetime, min_interval: timedelta) -> dict[str, object] | None:
        """Atomic: None when an attempt is not allowed now (interval or backoff), else the stored validators —
        and the attempt is written down at once, so a parallel caller or a crash cannot add a second one."""
        interval = max(min_interval, MIN_INTERVAL_FLOOR)
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM macro_feed2 WHERE url=?", (url,)).fetchone()
            state = dict(row) if row else {}
            retry_at = state.get("retry_at")
            if retry_at and from_wire(str(retry_at)) > now:
                return None
            attempt = state.get("attempt_at")
            if attempt and from_wire(str(attempt)) + interval > now:
                return None
            conn.execute(
                "INSERT INTO macro_feed2 (url, attempt_at) VALUES (?,?)"
                " ON CONFLICT(url) DO UPDATE SET attempt_at=excluded.attempt_at",
                (url, to_wire(now)),
            )
            return state

    def save(self, url: str, result: Fetched, *, now: datetime, max_backoff: timedelta) -> Health:
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM macro_feed2 WHERE url=?", (url,)).fetchone()
            state = dict(row) if row else {}
            if result.error is not None:
                failures = int(state.get("failures") or 0) + 1
                minutes = min(5.0 * 2 ** min(failures - 1, 20), max_backoff.total_seconds() / 60)
                conn.execute(
                    "UPDATE macro_feed2 SET ok=0, failures=?, retry_at=?, last_error=? WHERE url=?",
                    (failures, to_wire(now + timedelta(minutes=minutes)), result.error, url),
                )
                last_ok = state.get("last_ok_at")
                return Health(False, result.error, from_wire(str(last_ok)) if last_ok else None)
            conn.execute(
                "UPDATE macro_feed2 SET ok=1, failures=0, retry_at=NULL, last_error=NULL, last_ok_at=?,"
                " etag=COALESCE(?, etag), last_modified=COALESCE(?, last_modified) WHERE url=?",
                (to_wire(now), result.etag, result.last_modified, url),
            )
            for event in result.events:
                conn.execute(
                    "INSERT INTO macro_events2 (id, title, country, at, impact, forecast, previous,"
                    " first_seen_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET"
                    " impact=excluded.impact, forecast=excluded.forecast, previous=excluded.previous,"
                    " updated_at=excluded.updated_at, withdrawn_at=NULL",
                    (
                        event.id,
                        event.title,
                        event.country,
                        to_wire(event.at),
                        event.impact,
                        event.forecast,
                        event.previous,
                        to_wire(now),
                        to_wire(now),
                    ),
                )
            if result.changed:
                # The feed is the truth for the WHOLE week it covers (Sunday–Saturday New York): whatever
                # of that week is missing was cancelled, moved or renamed — withdrawn (kept for history),
                # never listed or announced. An empty week withdraws the week. (Codex review, round 2)
                cover_start, cover_end = feed_week(result.events[0].at if result.events else now)
                ids = [e.id for e in result.events]
                marks = ",".join("?" * len(ids)) or "''"
                conn.execute(
                    "UPDATE macro_events2 SET withdrawn_at=? WHERE withdrawn_at IS NULL"
                    " AND at >= ? AND at < ?"
                    f" AND id NOT IN ({marks})",  # noqa: S608 — only placeholders
                    (to_wire(now), to_wire(cover_start), to_wire(cover_end), *ids),
                )
                conn.execute(
                    "UPDATE macro_feed2 SET cover_start=?, cover_end=? WHERE url=?",
                    (to_wire(cover_start), to_wire(cover_end), url),
                )
        return Health(True, "", now)

    def health(self, url: str) -> Health:
        rows = self._db.query("SELECT * FROM macro_feed2 WHERE url=?", (url,))
        if not rows or not rows[0]["attempt_at"]:
            return Health(False, "noch nie abgerufen")
        state = rows[0]
        last_ok = state["last_ok_at"]
        return Health(
            bool(state["ok"]), str(state["last_error"] or ""), from_wire(last_ok) if last_ok else None
        )

    def coverage(self, url: str) -> tuple[datetime, datetime] | None:
        rows = self._db.query("SELECT cover_start, cover_end FROM macro_feed2 WHERE url=?", (url,))
        if not rows or not rows[0]["cover_start"]:
            return None
        return from_wire(rows[0]["cover_start"]), from_wire(rows[0]["cover_end"])

    def events(self, start: datetime, end: datetime) -> list[MacroEvent]:
        rows = self._db.query(
            "SELECT * FROM macro_events2 WHERE withdrawn_at IS NULL AND at >= ? AND at < ?"
            " ORDER BY at, country, title",
            (to_wire(start), to_wire(end)),
        )
        return [_event(row) for row in rows]

    def forget_old(self, *, before: datetime) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM macro_events2 WHERE at < ?", (to_wire(before),))

    # -- warnings: groups per release time, fenced, per channel ------------------------------------------

    def claim_group(
        self, at: datetime, *, currencies: tuple[str, ...], impacts: tuple[str, ...], now: datetime
    ) -> Claim | None:
        """ONE transaction picks the members (the relevant, not withdrawn events at ``at``) and claims them:
        takes over an abandoned pending group of that time (lease over, new members join it), or opens a group
        for members no group of that time has had yet — a follow-up when an event was added after a warning.
        Consensus snapshots are written with it."""
        wire = to_wire(at)
        token = secrets.token_hex(8)
        c_marks, i_marks = ",".join("?" * len(currencies)), ",".join("?" * len(impacts))
        with self._db.transaction() as conn:
            members = [
                _event(r)
                for r in conn.execute(
                    "SELECT * FROM macro_events2 WHERE at=? AND withdrawn_at IS NULL"
                    f" AND country IN ({c_marks}) AND impact IN ({i_marks}) ORDER BY country, title",  # noqa: S608
                    (wire, *currencies, *impacts),
                ).fetchall()
            ]
            if not members:
                return None
            pending = conn.execute(
                "SELECT key, claimed_at FROM macro_groups WHERE at=? AND status='pending'", (wire,)
            ).fetchone()
            # "covered" = still being worked on, or really announced (a member withdrawn before its group went
            # out is not — it becomes eligible again when the feed brings it back; Codex review, rounds 3+4)
            covered = {
                r["event_id"]
                for r in conn.execute(
                    "SELECT g.event_id FROM macro_group_events g JOIN macro_groups m ON m.key = g.key"
                    " WHERE m.at=? AND (m.status = 'pending' OR g.announced = 1)",
                    (wire,),
                ).fetchall()
            }
            if pending is not None:
                if from_wire(pending["claimed_at"]) > now - CLAIM_LEASE:
                    return None  # someone is working on it right now
                key = pending["key"]
                conn.execute(
                    "UPDATE macro_groups SET token=?, claimed_at=? WHERE key=?", (token, to_wire(now), key)
                )
                started = conn.execute(
                    "SELECT 1 FROM macro_deliveries WHERE key=? LIMIT 1", (key,)
                ).fetchone()
                # once a channel has sent, the group is frozen: a newcomer must not inherit that channel's
                # receipt — it waits for a follow-up group of its own (Codex review, round 3)
                join = [] if started else [e for e in members if e.id not in covered]
            else:
                join = [e for e in members if e.id not in covered]
                if not join:
                    return None  # everything at this time was already warned about
                count = conn.execute("SELECT COUNT(*) AS n FROM macro_groups WHERE at=?", (wire,)).fetchone()[
                    "n"
                ]
                key = wire if count == 0 else f"{wire}#{count + 1}"
                conn.execute(
                    "INSERT INTO macro_groups (key, at, status, token, claimed_at)"
                    " VALUES (?,?,'pending',?,?)",
                    (key, wire, token, to_wire(now)),
                )
            for event in join:
                conn.execute(
                    "INSERT OR IGNORE INTO macro_group_events (key, event_id) VALUES (?,?)", (key, event.id)
                )
                conn.execute(
                    "INSERT OR IGNORE INTO macro_snapshots (event_id, kind, taken_at, forecast, previous)"
                    " VALUES (?,'t_minus',?,?,?)",
                    (event.id, to_wire(now), event.forecast, event.previous),
                )
        return Claim(key, token, at, self.current_events(key))

    def current_events(self, key: str) -> tuple[MacroEvent, ...]:
        """What this group says. Before the first send: its members as they are NOW (a withdrawn one is left
        out). From the first send on: FROZEN to exactly what went out then — every channel gets the same
        warning; a member withdrawn later is dropped, one that came back is not added (it gets a follow-up).
        (Codex review, round 5)"""
        frozen = self._db.query("SELECT 1 FROM macro_group_events WHERE key=? AND sent=1 LIMIT 1", (key,))
        rows = self._db.query(
            "SELECT e.* FROM macro_group_events g JOIN macro_events2 e ON e.id = g.event_id"
            " WHERE g.key=? AND e.withdrawn_at IS NULL"
            + (" AND g.sent=1" if frozen else "")
            + " ORDER BY e.country, e.title",
            (key,),
        )
        return tuple(_event(r) for r in rows)

    def renew(self, claim: Claim, *, now: datetime) -> bool:
        """Still this caller's? Then the lease starts again — checked right before every send."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE macro_groups SET claimed_at=? WHERE key=? AND token=? AND status='pending'",
                (to_wire(now), claim.key, claim.token),
            )
            return cursor.rowcount > 0

    def release(self, claim: Claim) -> None:
        """Give a claim back at once (stop): the next round may take it over without waiting for the lease."""
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE macro_groups SET claimed_at=? WHERE key=? AND token=? AND status='pending'",
                (_EPOCH, claim.key, claim.token),
            )

    def delivered_channels(self, key: str) -> set[str]:
        rows = self._db.query("SELECT channel FROM macro_deliveries WHERE key=?", (key,))
        return {row["channel"] for row in rows}

    def record_delivery(
        self,
        claim: Claim,
        channel: str,
        events: tuple[MacroEvent, ...],
        *,
        now: datetime,
        certain: bool = True,
    ) -> bool:
        """The channel got ``events`` (``certain=False``: it may have — a send whose end is unknown is never
        repeated). The first delivery freezes the group's content. False when the claim is no longer this
        caller's (taken over) — then stop sending."""
        with self._db.transaction() as conn:
            row = conn.execute("SELECT status, token FROM macro_groups WHERE key=?", (claim.key,)).fetchone()
            if row is None or row["token"] != claim.token or row["status"] != "pending":
                return False
            first = conn.execute(
                "SELECT 1 FROM macro_group_events WHERE key=? AND sent=1 LIMIT 1", (claim.key,)
            ).fetchone()
            if first is None:
                for event in events:
                    conn.execute(
                        "UPDATE macro_group_events SET sent=1 WHERE key=? AND event_id=?",
                        (claim.key, event.id),
                    )
            conn.execute(
                "INSERT OR IGNORE INTO macro_deliveries (key, channel, delivered_at, certain)"
                " VALUES (?,?,?,?)",
                (claim.key, channel, to_wire(now), 1 if certain else 0),
            )
            return True

    def finish(self, claim: Claim, status: str, *, now: datetime) -> bool:
        """End the group. "delivered" marks as announced exactly the members that WENT OUT (the frozen
        content) — what Noah heard; anything else of the group stays eligible for a follow-up."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE macro_groups SET status=?, ended_at=? WHERE key=? AND token=? AND status='pending'",
                (status, to_wire(now), claim.key, claim.token),
            )
            if cursor.rowcount:
                conn.execute("UPDATE macro_group_events SET announced=1 WHERE key=? AND sent=1", (claim.key,))
                if status == ELSEWHERE:  # the other side (PC or core, M5d) warned for this time: all members
                    conn.execute("UPDATE macro_group_events SET announced=1 WHERE key=?", (claim.key,))
            return cursor.rowcount > 0

    def announced(self, event_id: str) -> bool:
        rows = self._db.query(
            "SELECT 1 FROM macro_group_events WHERE event_id=? AND announced=1", (event_id,)
        )
        return bool(rows)

    def snapshot(self, event_id: str) -> tuple[str, str] | None:
        rows = self._db.query(
            "SELECT forecast, previous FROM macro_snapshots WHERE event_id=? AND kind='t_minus'", (event_id,)
        )
        return (rows[0]["forecast"], rows[0]["previous"]) if rows else None


Fetch = Callable[..., Fetched]


class MacroService:
    def __init__(
        self,
        config: MacroConfig,
        store: MacroStore,
        *,
        clock: Clock = system_clock,
        fetch: Fetch = fetch_calendar,
    ) -> None:
        self._config = config
        self._store = store
        self._clock = clock
        self._fetch = fetch  # tests inject a fake instead of going online

    @property
    def config(self) -> MacroConfig:
        return self._config

    @property
    def store(self) -> MacroStore:
        return self._store

    def refresh(self) -> Health | None:
        """Fetch when an attempt is allowed (interval, backoff — reserved atomically first). Never raises."""
        now = self._clock()
        url = self._config.url
        state = self._store.reserve_fetch(url, now=now, min_interval=self._config.min_interval)
        if state is None:
            return None
        try:
            result = self._fetch(
                url,
                etag=state.get("etag"),
                last_modified=state.get("last_modified"),
                timeout_s=self._config.timeout_s,
            )
        except Exception as exc:  # noqa: BLE001 — a broken fetch is a health entry, not a crash
            result = Fetched(error=f"Fehler ({type(exc).__name__})")
        health = self._store.save(url, result, now=self._clock(), max_backoff=self._config.max_backoff)
        self._store.forget_old(before=now - self._config.keep)
        return health

    def health(self) -> Health:
        return self._store.health(self._config.url)

    def relevant(self, event: MacroEvent) -> bool:
        return event.country in self._config.currencies and event.impact in self._config.impacts

    def events(self, start: datetime, end: datetime, *, everything: bool = False) -> list[MacroEvent]:
        self.refresh()
        found = self._store.events(start, end)
        return found if everything else [e for e in found if self.relevant(e)]

    def coverage(self, start: datetime, end: datetime) -> str:
        """How much of [start, end) the feed's week covers: "full", "partial" or "none"."""
        cover = self._store.coverage(self._config.url)
        if cover is None:
            return "none"
        first, last = cover
        if start >= first and end <= last:
            return "full"
        return "partial" if start < last and end > first else "none"

    def cover(self) -> tuple[datetime, datetime] | None:
        """The feed week of the last successful fetch (Sunday–Sunday New York), in UTC."""
        return self._store.coverage(self._config.url)

    def due_claims(self, allowed: Callable[[], bool] = lambda: True) -> list[Claim]:
        """Release times with relevant events whose warning time has come, claimed for this caller. Past
        release times are never claimed; ``allowed`` (the kill switch) is asked after the fetch and before
        every claim —
        a stop during the fetch claims nothing."""
        self.refresh()
        if not allowed():
            return []
        now = self._clock()
        window = self._store.events(now, now + self._config.alert_before + timedelta(seconds=1))
        times = sorted(
            {e.at for e in window if self.relevant(e) and e.at - self._config.alert_before <= now < e.at}
        )
        claims = []
        for at in times:
            if not allowed():
                break
            claim = self._store.claim_group(
                at, currencies=self._config.currencies, impacts=self._config.impacts, now=now
            )
            if claim is not None:
                claims.append(claim)
        return claims

    def current(self, claim: Claim) -> tuple[MacroEvent, ...]:
        return tuple(e for e in self._store.current_events(claim.key) if self.relevant(e))

    def renew(self, claim: Claim) -> bool:
        return self._store.renew(claim, now=self._clock())

    def release(self, claim: Claim) -> None:
        self._store.release(claim)

    def delivered(self, claim: Claim) -> set[str]:
        return self._store.delivered_channels(claim.key)

    def record(
        self, claim: Claim, channel: str, events: tuple[MacroEvent, ...] = (), *, certain: bool = True
    ) -> bool:
        return self._store.record_delivery(claim, channel, events, now=self._clock(), certain=certain)

    def finish(self, claim: Claim, status: str) -> bool:
        return self._store.finish(claim, status, now=self._clock())

    def next_alert_at(self) -> datetime | None:
        """When the next warning is due — the clock can sleep until then (at most its own maximum)."""
        now = self._clock()
        for event in self._store.events(now, now + timedelta(days=8)):
            if self.relevant(event) and not self._store.announced(event.id):
                return max(now, event.at - self._config.alert_before)
        return None


# --- words ----------------------------------------------------------------------------------------

_WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag")
_CURRENCY_DE = {"USD": "US", "EUR": "Euro", "GBP": "Pfund", "JPY": "Yen", "CHF": "Franken", "CNY": "China"}


def german_number(value: str) -> str:
    """ "3.1%" → "3,1 %", "-0.2K" → "-0,2 K" — how Noah hears numbers."""
    text = re.sub(r"(\d)\.(\d)", r"\1,\2", value.strip())
    return re.sub(r"(\d)([%KMBT])$", r"\1 \2", text)


def _figures(event: MacroEvent) -> str:
    detail = []
    if event.forecast:
        detail.append(f"Prognose {german_number(event.forecast)}")
    if event.previous:
        detail.append(f"Vorwert {german_number(event.previous)}")
    return ", ".join(detail)


def event_line(event: MacroEvent, tz: ZoneInfo, *, with_day: bool = False, actual: str = "") -> str:
    """``actual`` is the OFFICIAL value with its source ("0,4 % laut BLS") — never from Forex Factory."""
    local = event.at.astimezone(tz)
    when = f"{_WEEKDAYS[local.weekday()]} {local:%H:%M}" if with_day else f"{local:%H:%M}"
    figures = _figures(event)
    return (
        f"{when} {_CURRENCY_DE.get(event.country, event.country)}: {event.title}"
        + (f", {figures}" if figures else "")
        + (f", Ist {actual}" if actual else "")
    )


def spoken_calendar(
    events: list[MacroEvent],
    label: str,
    config: MacroConfig,
    health: Health,
    *,
    with_day: bool,
    coverage: str = "full",
    cover: tuple[datetime, datetime] | None = None,
    actuals: dict[str, str] | None = None,
) -> str:
    """German answer, attributed to the source, always honest about a stale source and about a period the
    one-week feed covers only partly or not at all — both are said, independently of each other."""
    scope = " und ".join(_CURRENCY_DE.get(c, c) for c in config.currencies)
    warning = ""
    if not health.ok:
        since = (
            f" (Stand {health.last_ok_at.astimezone(config.tz):%d.%m. %H:%M})" if health.last_ok_at else ""
        )
        warning = f" An Forex Factory komme ich gerade nicht heran{since}."
    if coverage == "none":
        return (
            f"Für {label.lower()} habe ich noch keine Termine — Forex Factory liefert nur die laufende "
            f"Woche.{warning}"
        )
    if coverage == "partial" and cover is not None:
        first, last = (moment.astimezone(config.tz) for moment in cover)
        span = f"{_WEEKDAYS[first.weekday()]} {first:%H:%M} bis {_WEEKDAYS[last.weekday()]} {last:%H:%M} Uhr"
        warning = f" Forex Factory deckt davon nur {span} ab.{warning}"
    if not events:
        return f"{label} stehen laut Forex Factory keine wichtigen {scope}-Daten an.{warning}"
    shown = events[:6]
    known = actuals or {}
    lines = "; ".join(event_line(e, config.tz, with_day=with_day, actual=known.get(e.id, "")) for e in shown)
    more = f" Und {len(events) - len(shown)} weitere im Fenster." if len(events) > len(shown) else ""
    return f"{label} laut Forex Factory: {lines}.{more}{warning}"


def minutes_phrase(minutes: int) -> str:
    return "einer Minute" if minutes == 1 else f"{minutes} Minuten"


def spoken_alert(
    events: list[MacroEvent] | tuple[MacroEvent, ...], config: MacroConfig, *, now: datetime
) -> str:
    """ONE warning for everything released at the same moment ("CPI m/m" and "CPI y/y" at 14:30)."""
    first = min(events, key=lambda e: e.at)
    minutes = max(1, math.ceil((first.at - now).total_seconds() / 60))
    local = first.at.astimezone(config.tz)
    parts = []
    for event in events:
        who = _CURRENCY_DE.get(event.country, event.country)
        figures = _figures(event)
        parts.append(f"{who} {event.title}" + (f" ({figures})" if figures else ""))
    return f"In {minutes_phrase(minutes)}, um {local:%H:%M}, laut Forex Factory: {'; '.join(parts)}."


def quiet_windows(
    events: list[MacroEvent], quiet: timedelta
) -> list[tuple[datetime, datetime, list[MacroEvent]]]:
    """Noah's news rule as time windows: ``quiet`` before each release time up to the release (Noah 24.11.:
    after the number is out Ace may trade on it; until then nobody knows it); windows that touch are merged
    (CPI 14:30 and claims 14:30 are one window, 14:30 and 14:40 too)."""
    windows: list[tuple[datetime, datetime, list[MacroEvent]]] = []
    for event in sorted(events, key=lambda e: e.at):
        start, end = event.at - quiet, event.at
        if windows and start <= windows[-1][1]:
            first, last, members = windows[-1]
            windows[-1] = (first, max(last, end), [*members, event])
        else:
            windows.append((start, end, [event]))
    return windows


def briefing_economy(
    events: list[MacroEvent], config: MacroConfig, *, now: datetime, coverage: str
) -> tuple[str, list[str]]:
    """The briefing's "Wirtschaftsdaten" part: what is still coming today (relevant events only) and — when
    the news rule is on — the windows without new positions. Honest about a feed that does not cover today."""
    if coverage != "full":
        text = "Zum Wirtschaftskalender habe ich für heute keinen vollständigen Stand von Forex Factory."
        return text, [f"- _{text}_"]
    rest = [e for e in events if e.at >= now]
    if not rest:
        text = "Heute kommen laut Forex Factory keine wichtigen Wirtschaftsdaten mehr."
        return text, [f"- {text}"]
    lines = [f"- {event_line(e, config.tz)}" for e in rest]
    names = "; ".join(event_line(e, config.tz) for e in rest[:4])
    spoken = f"Wichtige Wirtschaftsdaten heute laut Forex Factory: {names}."
    if config.quiet > timedelta():
        spans = [
            f"{start.astimezone(config.tz):%H:%M} bis {end.astimezone(config.tz):%H:%M}"
            for start, end, _ in quiet_windows(rest, config.quiet)
        ]
        rule = f"Deine News-Regel: keine neuen Positionen von {', '.join(spans)} Uhr."
        spoken += f" {rule}"
        lines.append(f"- **{rule}**")
    return spoken, lines
