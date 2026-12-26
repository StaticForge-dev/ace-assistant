"""Reminders Noah set on the PC by voice — by Telegram while the PC is off (M5d, upgrade of 2026-10-19:
„Stimm-Erinnerungen auf den Server spiegeln“). ENTSCHEIDUNGEN → Architektur 2026-10-20.

* **The mirror.** The PC sends its still-pending calendar entries (``calendar.mirror``: the whole list — at
  most ``MAX_PENDING``, the PC's calendar refuses more — plus every cancellation not handed over yet, stamped
  ``as_of``) whenever they change and once after every start; the core keeps the newest list per device
  (``pc_reminders``). An older list never replaces a newer one. Only enrolled, not revoked devices count. The
  entries are Noah's own sentences (``personal``) — the same text the PC sends by Telegram anyway; ``core.db``
  is encrypted. Nothing is taken in while the Not-Aus holds (it waits in the inbox).
* **Who announces** — the same rule as the briefings (``duties.py``, kind ``erinnerung``, key = the entry's
  id): the PC asks the core first before it announces a due entry. The core takes one only if nobody has it
  and NO PC has been connected since its time, after ``GRACE`` — then it sends it by Telegram („vom Server —
  der PC ist aus“). A PC that comes back later asks, hears „core“ and never says it again.
* **Once the core's, kept by the core.** Before taking an entry the core copies it (``pc_reminders_owned``):
  a PC that hears „core“ marks it done and mirrors it no more, yet the core still has what it must send —
  a failed send is retried after ``RETRY`` (at least once, like every reminder in ``ace_kernel.calendar``).
  Only an explicit cancellation from the PC (its ``cancelled`` ids) stops it — checked again right before the
  send, and nothing while the Not-Aus holds (checked before taking and right before the send; ``by_telegram``
  once more).

What is left, said exactly: a PC that is on but cannot reach the core announces on its own after a short
wait — if the core, seeing no PC, sent it too, Noah gets it twice. A reminder set by voice in the last
seconds before the PC went off may not have been mirrored yet — then only the PC has it (it comes late, when
the PC is on again, never lost). A cancellation that arrives while the send is already under way cannot stop
it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ace_kernel.calendar import MAX_PENDING, Due, Entry
from ace_kernel.clock import from_wire, to_wire
from ace_kernel.db import Database
from ace_kernel.reminders import BERLIN, announcement
from loguru import logger

from .duties import Duties

TOOL = "calendar.mirror"
KIND = "erinnerung"
#: the PC gets this long after an entry's time before the core even looks (a PC starting up connects first)
GRACE = timedelta(minutes=1)
#: Codex 19.19/19.20: a PC that was only briefly there, or claimed a reminder and then went (crash, sleep),
#: hands it back after this long — a reminder told twice is harmless, one never told is not
PC_RECLAIM = timedelta(minutes=5)
#: a send that failed is tried again after this
RETRY = timedelta(minutes=2)
#: later than this after its time, the core says „Verspätete Erinnerung“
LATE = timedelta(minutes=10)
TICK_S = 30.0
MAX_ENTRIES = MAX_PENDING
MAX_TITLE = 300
SERVER_NOTE = "(Vom Server — der PC ist aus.)"
_ID = re.compile(r"cal-[0-9a-f]{12}")
_SERIES = re.compile(r"[0-9a-f]{32}")
#: far below SQLite's 64-bit integers: a bigger number is a broken list, never a stuck inbox
MAX_REV = 2**53
_KINDS = ("event", "reminder", "timer")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS pc_reminders (
    device TEXT NOT NULL, id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    starts_at TEXT NOT NULL, remind_at TEXT NOT NULL, PRIMARY KEY (device, id));
CREATE TABLE IF NOT EXISTS pc_reminders_seen (
    device TEXT PRIMARY KEY, as_of TEXT NOT NULL, series TEXT NOT NULL, rev INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS pc_reminders_owned (
    id TEXT PRIMARY KEY, device TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL,
    starts_at TEXT NOT NULL, remind_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pc_reminders_cancelled (id TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pc_reminders_sending (id TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pc_reminders_retired (
    device TEXT NOT NULL, series TEXT NOT NULL, PRIMARY KEY (device, series));
"""


def _moment(value: Any) -> datetime | None:
    """An ISO time WITH a zone (``Z`` or an offset), else None — never a guessed zone."""
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def clean_title(title: str) -> str:
    """Without control/format characters, whitespace collapsed — on both sides. JSON then needs at most 4
    bytes per character (a control character would take 6 as ``\\uXXXX``); titles are at most ``MAX_TITLE``
    (the kernel calendar refuses longer ones, the core drops them), so a full list of ``MAX_ENTRIES`` always
    fits into one link message (≤ 1 MB, tested with the real serializer)."""
    kept = "".join(
        " " if c.isspace() else c for c in title if c.isspace() or not unicodedata.category(c).startswith("C")
    )
    return " ".join(kept.split())


def _entry(item: Any) -> Entry | None:
    if not isinstance(item, dict):
        return None
    entry_id, kind, title = item.get("id"), item.get("kind"), item.get("title")
    if not (isinstance(entry_id, str) and _ID.fullmatch(entry_id)) or kind not in _KINDS:
        return None
    if not isinstance(title, str):
        return None
    title = clean_title(title)
    starts, remind = _moment(item.get("starts_at")), _moment(item.get("remind_at"))
    if not title or len(title) > MAX_TITLE or starts is None or remind is None:
        return None
    return Entry(id=entry_id, kind=kind, title=title, starts_at=starts, remind_at=remind)


def mirror_args(
    entries: list[Entry],
    as_of: datetime,
    cancelled: list[str] | None = None,
    *,
    series: str = "0" * 32,
    rev: int = 1,
) -> dict[str, Any]:
    """What the PC sends (``calendar.mirror``) — the shape ``PcReminders`` reads back. ``series`` + ``rev``
    order the lists (a durable counter on the PC, never its clock); a new ``series`` (the PC's database was
    reset) starts afresh. ``as_of`` is only shown („Stand …“)."""
    return {
        "series": series,
        "rev": rev,
        "as_of": to_wire(as_of),
        "entries": [
            {
                "id": e.id,
                "kind": e.kind,
                "title": clean_title(e.title),
                "starts_at": to_wire(e.starts_at),
                "remind_at": to_wire(e.remind_at),
            }
            for e in entries[:MAX_ENTRIES]
            if e.remind_at is not None
        ],
        "cancelled": list(cancelled or [])[:MAX_ENTRIES],
    }


def _row_entry(r: Any) -> Entry:
    return Entry(r["id"], r["kind"], r["title"], from_wire(r["starts_at"]), from_wire(r["remind_at"]))


class PcReminders:
    """The newest mirrored list of every PC, the entries the core took, the PCs' cancellations."""

    def __init__(self, db: Database, devices: Callable[[], list[str]], *, killswitch: Any = None) -> None:
        self._db = db
        self._devices = devices  # enrolled, not revoked
        self._kill = killswitch
        db.script(_SCHEMA)
        with db.transaction() as conn:  # Codex 44.07: a send cut off by a crash is over (it is retried —
            conn.execute("DELETE FROM pc_reminders_sending")  # at least once), newer lists may update it

    def handle(self) -> int:
        """The PCs' ``calendar.mirror`` messages, in the order they came. Malformed ones are dropped with a
        log line (never their text); the last good list stays. While the Not-Aus holds they wait."""
        if self._kill is not None and self._kill.is_set():
            return 0
        rows = self._db.query(
            "SELECT device, envelope_id, payload FROM core_inbox WHERE handled_at IS NULL"
            " AND kind = 'command' AND json_extract(payload, '$.tool') = ? ORDER BY rowid",
            (TOOL,),
        )
        done = 0
        for row in rows:
            try:
                payload = json.loads(row["payload"]) or {}
            except ValueError:
                payload = {}
            args = payload.get("args") if isinstance(payload, dict) else None
            if not self._apply(row["device"], args if isinstance(args, dict) else {}, row["envelope_id"]):
                break  # a stop came in between: this message and the rest wait in the inbox
            done += 1
        return done

    def _apply(self, device: str, args: dict[str, Any], envelope_id: str) -> bool:
        """Take one message in and mark it handled — one transaction, after a last look at the stop. False:
        the Not-Aus holds, nothing was written."""
        with self._db.transaction() as conn:
            if self._kill is not None and self._kill.is_set():
                return False
            conn.execute("SAVEPOINT mirror")
            try:
                self._write(conn, device, args)
            except (
                OverflowError,
                TypeError,
                ValueError,
            ) as exc:  # a broken message is used up, never retried
                conn.execute("ROLLBACK TO mirror")
                logger.warning(f"Erinnerungs-Spiegel vom PC unlesbar — verworfen ({type(exc).__name__})")
            conn.execute("RELEASE mirror")
            conn.execute(
                "UPDATE core_inbox SET handled_at = ? WHERE device = ? AND envelope_id = ?",
                (to_wire(datetime.now(UTC)), device, envelope_id),
            )
        return True

    def _write(self, conn: Any, device: str, args: dict[str, Any]) -> None:
        as_of, items, gone = _moment(args.get("as_of")), args.get("entries"), args.get("cancelled", [])
        series, rev = args.get("series"), args.get("rev")
        if (
            not (isinstance(series, str) and _SERIES.fullmatch(series))
            or type(rev) is not int
            or not 1 <= rev <= MAX_REV
        ):
            series = None
        if device not in self._devices() or as_of is None or not isinstance(items, list) or series is None:
            logger.warning("Erinnerungs-Spiegel vom PC unlesbar — verworfen")
            return
        if not isinstance(gone, list):
            gone = []
        entries = [e for e in (_entry(i) for i in items[:MAX_ENTRIES]) if e is not None]
        cancelled = [i for i in gone[:MAX_ENTRIES] if isinstance(i, str) and _ID.fullmatch(i)]
        broken = min(len(items), MAX_ENTRIES) - len(entries) + min(len(gone), MAX_ENTRIES) - len(cancelled)
        stamp = to_wire(as_of)
        # a cancellation counts whatever list it came with (even an older one): never sent after it
        conn.executemany(
            "INSERT OR IGNORE INTO pc_reminders_cancelled (id, at) VALUES (?, ?)",
            [(i, stamp) for i in cancelled],
        )
        if (
            broken
        ):  # Codex 19.22: a partly broken list never replaces the last good one (its cancellations count)
            logger.warning(f"Erinnerungs-Spiegel: {broken} Einträge unlesbar — die letzte gute Liste bleibt")
            return
        seen = conn.execute(
            "SELECT series, rev, as_of FROM pc_reminders_seen WHERE device = ?", (device,)
        ).fetchone()
        if seen is not None and seen["series"] == series and seen["rev"] >= rev:
            return  # an older list that came late (or the same again): the newer one stays
        retired = conn.execute(
            "SELECT 1 FROM pc_reminders_retired WHERE device = ? AND series = ?", (device, series)
        ).fetchone()
        if retired is not None:
            return  # a late list from before the PC's database was reset: never back to the old one
        if seen is not None and seen["series"] != series:
            # a new series (the PC's database was reset) replaces the old one by ARRIVAL, never by the clock:
            # the old series' outbox went with that database, and the link hands each device's messages over
            # in order — nothing of the old series can come after the first list of the new one
            conn.execute(
                "INSERT OR IGNORE INTO pc_reminders_retired (device, series) VALUES (?, ?)",
                (device, seen["series"]),
            )
        conn.execute("DELETE FROM pc_reminders WHERE device = ?", (device,))
        conn.executemany(
            "INSERT OR REPLACE INTO pc_reminders (device, id, kind, title, starts_at, remind_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [(device, e.id, e.kind, e.title, to_wire(e.starts_at), to_wire(e.remind_at)) for e in entries],
        )
        # Codex 19.23: a reminder the core took but has not started sending follows the PC's newer list
        # (moved or renamed) — what is under way stays as it was
        conn.execute(
            "UPDATE pc_reminders_owned SET kind = p.kind, title = p.title, starts_at = p.starts_at,"
            " remind_at = p.remind_at FROM pc_reminders p WHERE p.device = pc_reminders_owned.device"
            " AND p.id = pc_reminders_owned.id AND pc_reminders_owned.device = ?"
            " AND pc_reminders_owned.id NOT IN (SELECT id FROM pc_reminders_sending)",
            (device,),
        )
        conn.execute(
            "INSERT INTO pc_reminders_seen (device, as_of, series, rev) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(device) DO UPDATE SET as_of = excluded.as_of, series = excluded.series,"
            " rev = excluded.rev",
            (device, stamp, series, rev),
        )

    def _rows(self, where: str, params: tuple[Any, ...]) -> list[Entry]:
        devices = self._devices()
        if not devices:
            return []
        marks = ",".join("?" for _ in devices)
        rows = self._db.query(
            f"SELECT * FROM pc_reminders WHERE device IN ({marks}) AND {where}"  # noqa: S608 — fixed parts
            " AND id NOT IN (SELECT id FROM pc_reminders_cancelled) ORDER BY remind_at, id",
            (*devices, *params),
        )
        found: dict[str, Entry] = {}
        for r in rows:
            found.setdefault(r["id"], _row_entry(r))
        return list(found.values())

    def due(self, until: datetime) -> list[Entry]:
        """Mirrored entries whose reminder time is at or before ``until``."""
        return self._rows("remind_at <= ?", (to_wire(until),))

    def between(self, start: datetime, end: datetime) -> list[Entry]:
        """Mirrored events and reminders starting in [start, end) — for the agenda and the briefings."""
        return self._rows(
            "starts_at >= ? AND starts_at < ? AND kind != 'timer'", (to_wire(start), to_wire(end))
        )

    def as_of(self) -> datetime | None:
        """When the newest list was made on a PC (None: never mirrored)."""
        devices = self._devices()
        rows = self._db.query("SELECT device, as_of FROM pc_reminders_seen")
        stamps = [from_wire(r["as_of"]) for r in rows if r["device"] in devices]
        return max(stamps) if stamps else None

    def own(self, entry: Entry) -> bool:
        """The core's copy of an entry it is about to take, with the device that mirrored it — what it sends,
        whatever the PC mirrors later. False: neither mirrored by an enrolled PC nor owned already."""
        devices = self._devices()
        if not devices:
            return False
        marks = ",".join("?" for _ in devices)
        with self._db.transaction() as conn:
            if self._kill is not None and self._kill.is_set():
                return False  # right before the write: nothing copied while the Not-Aus holds
            conn.execute(
                "INSERT OR IGNORE INTO pc_reminders_owned (id, device, kind, title, starts_at, remind_at)"
                " SELECT id, device, kind, title, starts_at, remind_at FROM pc_reminders"
                f" WHERE id = ? AND device IN ({marks}) ORDER BY device LIMIT 1",  # noqa: S608
                (entry.id, *devices),
            )
            row = conn.execute(
                f"SELECT 1 FROM pc_reminders_owned WHERE id = ? AND device IN ({marks})",  # noqa: S608
                (entry.id, *devices),
            ).fetchone()
        return row is not None

    def owned(self, ids: list[str]) -> list[Entry]:
        """The core's copies of these ids — only from devices still enrolled (a revoked PC's never come)."""
        devices = self._devices()
        if not ids or not devices:
            return []
        marks, dmarks = ",".join("?" for _ in ids), ",".join("?" for _ in devices)
        rows = self._db.query(
            f"SELECT * FROM pc_reminders_owned WHERE id IN ({marks}) AND device IN ({dmarks})",  # noqa: S608
            (*ids, *devices),
        )
        return [_row_entry(r) for r in rows]

    def cancelled(self, entry_id: str) -> bool:
        return bool(self._db.query("SELECT 1 FROM pc_reminders_cancelled WHERE id = ?", (entry_id,)))

    def end_send(self, entry_id: str) -> None:
        """A send attempt failed: no longer under way (the next attempt marks it again) — and the core's copy
        catches up with a newer PC list that came during the attempt (Codex 19.23 r2)."""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM pc_reminders_sending WHERE id = ?", (entry_id,))
            conn.execute(
                "UPDATE pc_reminders_owned SET kind = p.kind, title = p.title, starts_at = p.starts_at,"
                " remind_at = p.remind_at FROM pc_reminders p WHERE p.device = pc_reminders_owned.device"
                " AND p.id = pc_reminders_owned.id AND pc_reminders_owned.id = ?",
                (entry_id,),
            )

    def begin_send(self, entry_id: str) -> bool:
        """THE point from which the send is under way: not cancelled AND the core's copy comes from a device
        that is still enrolled — both checked in the same transaction that writes it down. Lists (with their
        cancellations) and revocations are written in transactions too, so each is either in before this point
        (→ False, nothing sent) or comes after it (the send already started)."""
        with self._db.transaction() as conn:
            if self._kill is not None and self._kill.is_set():
                return False  # right before the write: nothing marked while the Not-Aus holds
            if conn.execute("SELECT 1 FROM pc_reminders_cancelled WHERE id = ?", (entry_id,)).fetchone():
                return False
            enrolled = conn.execute(
                "SELECT 1 FROM pc_reminders_owned o JOIN devices d ON d.device_id = o.device"
                " WHERE o.id = ? AND d.revoked_at IS NULL",
                (entry_id,),
            ).fetchone()
            if enrolled is None:
                return False
            conn.execute(
                "INSERT OR REPLACE INTO pc_reminders_sending (id, at) VALUES (?, ?)",
                (entry_id, to_wire(datetime.now(UTC))),
            )
        return True


def as_of_text(as_of: datetime, now: datetime) -> str:
    """ "heute 11:58" / "am 19.10. 23:30" — when the PC's entries were last seen."""
    local, today = as_of.astimezone(BERLIN), now.astimezone(BERLIN).date()
    return f"heute {local:%H:%M}" if local.date() == today else f"am {local.day}.{local.month}. {local:%H:%M}"


class ServerReminders:
    def __init__(
        self,
        store: PcReminders,
        duties: Duties,
        send: Callable[[str], Awaitable[bool]],
        *,
        clock: Callable[[], datetime],
        killswitch: Any,
    ) -> None:
        self._store = store
        self._duties = duties
        self._send = send
        self._clock = clock
        self._kill = killswitch
        self._retry: dict[str, datetime] = {}  # entry id → not before (this run)
        self._stop = asyncio.Event()

    async def tick(self) -> int:
        if self._kill.is_set():
            return (
                0  # nothing taken in, nothing taken, nothing said: after the stop is lifted they come (late)
            )
        await asyncio.to_thread(self._store.handle)
        await asyncio.to_thread(self._duties.handle_pc)
        # the core's own unsent jobs (kept by the core) first, then the mirrored entries that are due
        taken = await asyncio.to_thread(self._duties.jobs_in, KIND, "taken")
        candidates = {e.id: e for e in await asyncio.to_thread(self._store.owned, taken)}
        for entry in await asyncio.to_thread(self._store.due, self._clock() - GRACE):
            candidates.setdefault(entry.id, entry)
        sent = 0
        for entry in sorted(candidates.values(), key=lambda e: (e.remind_at, e.id)):
            if await self._one(entry):
                sent += 1
        return sent

    async def _one(self, entry: Entry) -> bool:
        assert entry.remind_at is not None
        now = self._clock()
        if self._retry.get(entry.id, now) > now:
            return False
        if entry.remind_at > now:
            return False  # Codex 19.23: moved to later by a newer list — not before its new time
        state = await asyncio.to_thread(self._duties.state, KIND, entry.id)
        if state == "pc" and await asyncio.to_thread(self._duties.stale_claim, KIND, entry.id, PC_RECLAIM):
            state = None  # the PC took it and went: the core may take it back
        if state is not None and state != "taken":
            self._retry.pop(entry.id, None)  # 19.24: over or the PC's — its retry time is never asked again
            return False  # the PC's, or over
        if self._kill.is_set():
            return False  # nothing written while the Not-Aus holds
        if await asyncio.to_thread(self._store.cancelled, entry.id):
            self._retry.pop(entry.id, None)  # Codex 19.24: a cancelled one never needs its retry time again
            if state == "taken" and not self._kill.is_set():  # cancelled after the core took it: never sent
                await asyncio.to_thread(self._duties.finish, KIND, entry.id, "missed")
            return False
        if state is None and not await asyncio.to_thread(
            self._duties.core_may, KIND, entry.id, entry.remind_at, PC_RECLAIM
        ):
            return False  # a PC was there since its time: it announces it
        if self._kill.is_set():
            return False
        if not await asyncio.to_thread(self._store.own, entry):  # before taking: once the core's, never lost
            return False  # no enrolled PC mirrored it (revoked meanwhile)
        if self._kill.is_set():
            return False  # a stop while the copy was written: not taken
        if not await asyncio.to_thread(self._duties.take, KIND, entry.id, entry.remind_at, PC_RECLAIM):
            return False  # a PC asked or came in the very last moment: its job
        # right before sending: a revoked PC, a cancellation or a Not-Aus that came meanwhile holds it — the
        # cancellation last (it can arrive any moment through ``fresh()``), then the stop
        if not await asyncio.to_thread(self._store.owned, [entry.id]):
            return False
        if self._kill.is_set() or not await asyncio.to_thread(self._store.begin_send, entry.id):
            return False  # cancelled, or its PC revoked, before the send got under way
        # Codex 44.07: the text comes from the core's copy as it stands NOW — frozen by the marker, so a newer
        # PC list that moved or renamed it meanwhile is what goes out (or waits for its new time)
        current = await asyncio.to_thread(self._store.owned, [entry.id])
        if not current or current[0].remind_at is None or current[0].remind_at > self._clock():
            await asyncio.to_thread(self._store.end_send, entry.id)
            return False
        entry = current[0]
        assert entry.remind_at is not None
        text = f"{announcement(Due(entry, late=now - entry.remind_at > LATE))}\n\n{SERVER_NOTE}"
        if self._kill.is_set():  # nothing awaited between this look and the send
            await asyncio.to_thread(self._store.end_send, entry.id)
            return False
        try:
            sent = await self._send(text)
        except Exception as exc:  # noqa: BLE001 — may not have gone out: at least once, tried again later
            logger.warning(f"PC-Erinnerung vom Server nicht gesendet ({type(exc).__name__})")
            sent = False
        if not sent:
            self._retry[entry.id] = self._clock() + RETRY
            # the attempt is over: until the next one a newer PC list may move or rename it (Codex 19.23)
            await asyncio.to_thread(self._store.end_send, entry.id)
            return False
        self._retry.pop(entry.id, None)
        await asyncio.to_thread(self._duties.finish, KIND, entry.id, "sent")
        logger.info("PC-Erinnerung vom Server per Telegram (kein PC verbunden)")  # never the text (personal)
        return True

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock
                logger.warning(f"Server-Erinnerungen gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), TICK_S)

    def stop(self) -> None:
        self._stop.set()
