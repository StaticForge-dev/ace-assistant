"""The PC's half of ``ace_core.duties`` (M5d): who delivers a briefing, an economic-data warning or a
reminder set on the PC (``erinnerung``, mirrored to the core — ``reminder_mirror.py``).

* **Ask first.** Before the briefing clock delivers a slot, it asks the core (``duty.ask`` with a fresh
  nonce, durable in the link outbox). The core — the one place that decides — answers ``pc`` (deliver it) or
  ``core`` (the core sent it while the PC was away: written down as delivered here, never repeated). The
  answer is kept in this PC's database; only an answer to OUR question (same nonce) counts.
* **No answer** (the core cannot be reached): the PC delivers on its own after ``ASK_WAIT_S`` — or earlier,
  so that it still makes its window (``permit(…, left_s)``). The core must never cost Noah his briefing; if
  the core sent it too meanwhile, Noah reads it twice (ENTSCHEIDUNGEN).
* **After delivering**, the PC reports it (``duty.done``).
* **Conflicts** (PLAN §13 „Core gewinnt, Konflikt → HUD-Hinweis“): the core answers a report for a job that
  was already its own with ``duty.conflict``. The core's record stands; the PC keeps the conflict once (by
  kind + key), tells Noah in the HUD and writes it to the audit. The System window lists the last 7 days.

Without a link (not enrolled at a core) nothing is asked or reported — the PC is the only one delivering.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ace_core.briefing import BriefingLog
from ace_core.duties import ANSWER, ASK, CONFLICT, CORE_STATES, TOOL, valid, valid_nonce
from ace_kernel.clock import from_wire, to_wire
from ace_kernel.db import Database
from loguru import logger

CORE = "core"
#: how long the PC waits for the core's answer before it delivers on its own (core away)
ASK_WAIT_S = 300.0
#: what must stay of the window when the PC stops waiting (time to build and say it)
MARGIN_S = 60.0
#: a due reminder waits at most this long for the core's answer (it comes in about a second when linked)
REMIND_WAIT_S = 15.0
BOOT_GRACE_S = 300.0
ASK_POLL_S = 0.5
_SCHEMA = """
CREATE TABLE IF NOT EXISTS duties_asked (
    kind TEXT NOT NULL, key TEXT NOT NULL, nonce TEXT NOT NULL, owner TEXT, PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS duties_answers (
    nonce TEXT PRIMARY KEY, kind TEXT NOT NULL, key TEXT NOT NULL, owner TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS duties_conflicts (
    kind TEXT NOT NULL, key TEXT NOT NULL, core_state TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (kind, key));
"""
#: the System window shows conflicts of this many days
CONFLICT_DAYS = 7
_WHAT = {
    "briefing": "Briefing", "makro": "Makro-Warnung", "erinnerung": "Erinnerung", "paper": "Paper-Hinweis",
}  # fmt: skip


def conflict_text(kind: str, key: str, core_state: str) -> str:
    """What Noah reads — fixed sentences built from the checked fields only (no free text from the core)."""
    what = _WHAT.get(kind, "Meldung")
    if kind == "briefing":
        slot, _, day = key.partition(":")
        what = f"{slot.capitalize()}-Briefing {day}" if slot and day else what
    elif kind == "makro":
        what = f"Makro-Warnung ({key})"
    head = f"Abgleich mit dem Server: „{what}“"
    if core_state == "missed":
        return f"{head} meldete der Server als nicht zugestellt — der PC hatte es aber geliefert."
    away = "(der PC war in der Zeit vom Server getrennt)"
    if core_state in (
        "taken",
        "sending",
    ):  # „sending“: the server's Telegram send is under way, not confirmed
        return f"{head} kam vom PC, der Server schickt es evtl. noch per Telegram {away}."
    return f"{head} kam doppelt — auch vom Server per Telegram {away}. Es gilt der Stand des Servers."


def recent_conflicts(db: Database, now: datetime, days: int = CONFLICT_DAYS) -> list[dict[str, Any]]:
    """The conflicts of the last ``days``, newest first (none before the table exists)."""
    since = now - timedelta(days=days)
    try:
        rows = db.query("SELECT kind, key, core_state, at FROM duties_conflicts ORDER BY at DESC")
    except Exception:  # noqa: BLE001 — no table yet (never linked): no conflicts
        return []
    return [dict(r) for r in rows if from_wire(r["at"]) >= since]


def system_item(data: Path, now: datetime | None = None) -> dict[str, Any]:
    """The System window's line „Abgleich mit dem Server“ (PLAN §13): the conflicts of the last 7 days."""
    found = recent_conflicts(Database(data / "desktop.db"), now or datetime.now(UTC))
    detail = (
        f"{len(found)} in {CONFLICT_DAYS} Tagen — zuletzt: "
        + conflict_text(found[0]["kind"], found[0]["key"], found[0]["core_state"])
        if found
        else "keine Konflikte"
    )
    return {
        "id": "sys-sync",
        "title": "Abgleich mit dem Server",
        "detail": detail[:300],
        "chip": {"label": str(len(found)), "tone": "warn" if found else "ok"},
    }


class PcDuties:
    def __init__(
        self,
        db: Database,
        link: Any = None,
        *,
        monotonic: Any = time.monotonic,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._link = link  # core_link.LinkClient (its durable ``outbox``)
        self._monotonic = monotonic
        self._clock = clock or (lambda: datetime.now(UTC))
        self._asked_at: dict[tuple[str, str], float] = {}  # this run: when a question went out
        self._started = monotonic()
        self._seen_online = False  # the link was up at least once since this start (``BOOT_GRACE_S``)
        #: told once per new conflict (HUD hint + audit) — set by the voice server; failures are only logged
        self.on_conflict: list[Callable[[str, dict[str, str]], None]] = []
        db.script(_SCHEMA)

    def attach(self, link: Any) -> None:
        self._link = link

    @property
    def linked(self) -> bool:
        return self._link is not None

    def send(self, tool: str, args: dict[str, Any]) -> None:
        """A durable command to the core, delivered on this or the next connection."""
        self._put(tool, args)

    def _put(self, tool: str, args: dict[str, Any]) -> None:
        command_id = f"pc-{uuid.uuid4().hex}"
        stamp = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self._link.outbox.put(CORE, "command", {
            "id": command_id, "tool": tool, "args": args, "target": "core",
            "job_id": None, "idempotency_key": command_id,
            "provenance": [{"source": "system", "ref": "pc", "ts": stamp}],
        })  # fmt: skip

    def permit(self, kind: str, key: str, left_s: float, *, wait_s: float = ASK_WAIT_S) -> bool | None:
        """May the PC deliver (kind, key)? True / False (the core has it) / None (no answer yet — ask again
        next round). ``left_s``: seconds left in the window — the wait never eats the time to deliver;
        ``wait_s``: how long the PC waits at most for the core (a reminder must not come minutes late)."""
        if self._link is None:
            return True
        now = self._monotonic()
        if getattr(self._link, "online", True):
            self._note_online(now)
        rows = self._db.query("SELECT nonce, owner FROM duties_asked WHERE kind = ? AND key = ?", (kind, key))
        if rows and rows[0]["owner"] is not None:
            return rows[0]["owner"] == "pc"
        if not rows:
            # the question goes into the durable outbox FIRST, then it is remembered: a crash in between only
            # means a fresh question next round (the core answers both; an unknown nonce is ignored, Codex r4)
            nonce = uuid.uuid4().hex
            self._put(ASK, {"kind": kind, "key": key, "nonce": nonce})
            with self._db.transaction() as conn:
                conn.execute(
                    "INSERT INTO duties_asked (kind, key, nonce) VALUES (?, ?, ?)", (kind, key, nonce)
                )
        owner = self._adopt(kind, key)  # an answer may have come before the question was remembered
        if owner is not None:
            return owner == "pc"
        started = self._asked_at.setdefault((kind, key), now)
        waited = now - started
        booting = not self._seen_online and now - self._started < BOOT_GRACE_S
        if booting and left_s > MARGIN_S:
            return None  # Tailscale/the link not up yet after the start: ask again next round
        if waited >= wait_s or left_s <= MARGIN_S:
            logger.warning(f"Server antwortet nicht — {kind} {key} kommt vom PC")
            return True
        return None

    def _note_online(self, now: float) -> None:
        """The link is (or was just) up: the boot is over. The first time, every pending question gets its
        full wait from now — it only reached the core with the link."""
        if not self._seen_online:
            self._seen_online = True
            self._asked_at = dict.fromkeys(self._asked_at, now)

    async def ask(self, kind: str, key: str, *, wait_s: float, stop: Any = None) -> bool:
        """``permit`` until it decides (at most ``wait_s``): True = the PC delivers, False = the core did.
        ``stop()`` true (a Not-Aus) ends the wait with True — the caller checks the stop itself before it
        says anything."""
        return (await self.ask_many(kind, [key], wait_s=wait_s, stop=stop))[key]

    async def ask_many(
        self, kind: str, keys: list[str], *, wait_s: float, stop: Any = None
    ) -> dict[str, bool]:
        """``ask`` for several keys at once — all questions go out together, so a backlog (the core away)
        waits ``wait_s`` once, not once per key. ``stop()`` is looked at before every question (each one is
        written to the outbox): once it is true, nothing more is asked and the rest counts as True."""
        stopped = (lambda: False) if stop is None else stop

        def round_(open_: list[str]) -> dict[str, bool | None]:
            answers: dict[str, bool | None] = {}
            for k in open_:
                if stopped():
                    break
                answers[k] = self.permit(kind, k, float("inf"), wait_s=wait_s)
            return answers

        decided: dict[str, bool] = {}
        open_ = list(dict.fromkeys(keys))
        while open_:
            if stopped():
                decided.update(dict.fromkeys(open_, True))
                break
            for key, allowed in (await asyncio.to_thread(round_, open_)).items():
                if allowed is not None:
                    decided[key] = allowed
            open_ = [k for k in open_ if k not in decided]
            if open_ and not stopped():
                await asyncio.sleep(ASK_POLL_S)
        return decided

    def report(self, kind: str, key: str) -> None:
        """The PC delivered (kind, key): tell the core. Raises if it cannot be written (the caller logs)."""
        if self._link is None or not valid(kind, key):
            return
        self._put(TOOL, {"kind": kind, "key": key})

    def from_core(self, tool: str, args: dict[str, Any]) -> None:
        """``duty.answer``: ALWAYS kept by its nonce (it may arrive before the question is remembered, Codex
        r5), then matched to OUR question (same nonce). Idempotent — a resent answer writes the same.
        ``duty.conflict``: see ``_conflict``."""
        if tool == CONFLICT:
            self._conflict(args)
            return
        if tool != ANSWER:
            return
        kind, key, nonce, owner = args.get("kind"), args.get("key"), args.get("nonce"), args.get("owner")
        if not (valid(kind, key) and valid_nonce(nonce) and owner in ("pc", "core")):
            logger.warning("Antwort vom Server unlesbar — verworfen")
            return
        self._note_online(self._monotonic())  # an answer came: the link is up
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO duties_answers (nonce, kind, key, owner) VALUES (?, ?, ?, ?)",
                (nonce, kind, key, owner),
            )
        self._adopt(kind, key)

    def _conflict(self, args: dict[str, Any]) -> None:
        """Kept once by (kind, key) — a resend tells nobody again. The row comes first: a crash before the
        hint loses only the toast, the System window still lists it. Only the core's states count."""
        kind, key, state = args.get("kind"), args.get("key"), args.get("core_state")
        if not (valid(kind, key) and state in CORE_STATES):
            logger.warning("Abgleich vom Server unlesbar — verworfen")
            return
        with self._db.transaction() as conn:
            fresh = conn.execute(
                "INSERT OR IGNORE INTO duties_conflicts (kind, key, core_state, at) VALUES (?, ?, ?, ?)",
                (kind, key, state, to_wire(self._clock())),
            ).rowcount == 1  # fmt: skip
        if not fresh:
            return
        text = conflict_text(kind, key, state)
        for listener in self.on_conflict:
            try:
                listener(text, {"kind": kind, "key": key, "core_state": state})
            except Exception as exc:  # noqa: BLE001 — a hint that fails must not stop the link
                logger.warning(f"Abgleich-Hinweis nicht gezeigt: {type(exc).__name__}")

    def _adopt(self, kind: str, key: str) -> str | None:
        """The answer to the remembered question of (kind, key), if it is in: written to the question;
        ``core`` → the briefing counts as delivered here (never repeated). Returns the owner, or None."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT a.owner AS owner, q.owner AS known FROM duties_asked q"
                " JOIN duties_answers a ON a.nonce = q.nonce AND a.kind = q.kind AND a.key = q.key"
                " WHERE q.kind = ? AND q.key = ?",
                (kind, key),
            ).fetchone()
            if row is None:
                return None
            if row["known"] is None:
                conn.execute(
                    "UPDATE duties_asked SET owner = ? WHERE kind = ? AND key = ?", (row["owner"], kind, key)
                )
        if row["owner"] == "core" and kind == "briefing":
            slot, _, day = key.partition(":")
            if slot and day:
                BriefingLog(self._db).delivered_elsewhere(slot, day, now=datetime.now(UTC))
        return row["owner"]
