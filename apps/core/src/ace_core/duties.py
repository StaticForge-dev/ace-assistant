"""Who delivers a scheduled message — the PC or the core (M5d, PLAN §14 „Briefings … HUD, wenn PC an,
sonst Telegram“, Noah 2026-10-19: Telegram lives on the server). ENTSCHEIDUNGEN → Architektur 2026-10-19.

The core is the ONE place that decides, per job (``kind`` + ``key``, e.g. ``briefing`` /
``morgen:2026-10-20``), under one lock:

* **The PC asks first** (``duty.ask {kind, key, nonce}``) before it delivers anything. Nobody has the job →
  it becomes the PC's (``pc``); the answer (``duty.answer``, same nonce) says whose it is. A PC that gets
  „core“ never delivers it (the core sent it while the PC was away).
* **The core takes a job** only if nobody has it AND no PC has been connected since it became due (presence
  is written down when a session opens and when it closes; a session still open when the core went down
  counts as present until it is back). A PC that is around asks within seconds — the core waits ``GRACE``
  before it even looks. Taken jobs: ``taken`` → ``sent``, or ``missed`` with a notice to Noah once their
  window ran out unsent.
* **After delivering**, the PC reports it (``duty.done``) → ``pc_done``.
* **Reconciling (PLAN §13 „Core gewinnt, Konflikt → HUD-Hinweis“, plan-audit 1.67):** a report for a job
  that is already the core's (``taken``/``sending``/``sent``/``missed``) never changes the core's record —
  it is written down once as a conflict and the PC hears ``duty.conflict`` (kind, key, the core's state), so
  Noah learns why something came twice or why „nicht zugestellt“ was wrong.

What is left, said exactly: a PC that cannot reach the core delivers on its own after a bounded wait (the
core must never cost Noah his briefing) — if the core, seeing no PC, sent it too, Noah reads it twice (and
since 2026-10-23 is told so once the PC is back).
Briefings are at-least-once on purpose (PLAN: never silently lost): Telegram took a message and the core died
before writing it down → it is sent again. A job the PC owns but never reported (it crashed and did not come
back within the window) gets no notice from the core.
"""

from __future__ import annotations

import json
import re
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from ace_kernel.clock import from_wire, to_wire
from ace_kernel.db import Database
from ace_kernel.link import Outbox
from loguru import logger

TOOL = "duty.done"
ASK = "duty.ask"
ANSWER = "duty.answer"
CONFLICT = "duty.conflict"
KINDS = ("briefing", "makro", "erinnerung", "post", "paper")
CORE_STATES = ("taken", "sending", "sent", "missed")
PC_STATES = ("pc", "pc_done")
_KEY = re.compile(r"[0-9A-Za-z:._+-]{1,80}")
_NONCE = re.compile(r"[0-9a-f]{16,32}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS duties_done (
    kind TEXT NOT NULL, key TEXT NOT NULL, by TEXT NOT NULL, at TEXT NOT NULL, state TEXT NOT NULL,
    PRIMARY KEY (kind, key));
CREATE TABLE IF NOT EXISTS duties_seen (
    device TEXT PRIMARY KEY, at TEXT NOT NULL, open INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS duties_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS duties_conflicts (
    kind TEXT NOT NULL, key TEXT NOT NULL, device TEXT NOT NULL, core_state TEXT NOT NULL, at TEXT NOT NULL,
    PRIMARY KEY (kind, key, device));
"""


def valid(kind: Any, key: Any) -> bool:
    return kind in KINDS and isinstance(key, str) and bool(_KEY.fullmatch(key))


def valid_nonce(nonce: Any) -> bool:
    return isinstance(nonce, str) and bool(_NONCE.fullmatch(nonce))


def _pc(device: str) -> str:
    """``by`` of a PC's claim: bound to the device that asked (Codex 44.09)."""
    return f"pc:{device}"


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Duties:
    def __init__(
        self,
        db: Database,
        outbox: Outbox,
        *,
        connected: Callable[[str], bool],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._outbox = outbox
        self._connected = connected
        self._clock = clock or (lambda: datetime.now(UTC))
        #: one decision at a time: a connection, a PC's question or report, the core taking a job
        self._lock = threading.RLock()
        db.script(_SCHEMA)
        with db.transaction() as conn:  # the first start ever: nothing before it was this system's job
            conn.execute(
                "INSERT OR IGNORE INTO duties_meta (key, value) VALUES ('started', ?)",
                (to_wire(self._clock()),),
            )
        self.started = from_wire(db.query("SELECT value FROM duties_meta WHERE key = 'started'")[0]["value"])
        self.recover()

    # --- presence ------------------------------------------------------------------------------------------

    def recover(self) -> None:
        """At start: a session that was still open when the core went down (no close was written) counts as
        present until now — the PC may have been there all along."""
        with self._db.transaction() as conn:
            conn.execute("UPDATE duties_seen SET at = ?, open = 0 WHERE open = 1", (to_wire(self._clock()),))

    def devices(self) -> list[str]:
        rows = self._db.query("SELECT device_id FROM devices WHERE revoked_at IS NULL ORDER BY device_id")
        return [r["device_id"] for r in rows]

    def present(self, device: str, *, open_: bool) -> None:
        """A session of ``device`` opened (``open_``) or closed — it was there at this moment."""
        with self._lock, self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO duties_seen (device, at, open) VALUES (?, ?, ?)"
                " ON CONFLICT(device) DO UPDATE SET at = excluded.at, open = excluded.open",
                (device, to_wire(self._clock()), 1 if open_ else 0),
            )

    def connected(self, device: str) -> None:
        self.present(device, open_=True)

    def disconnected(self, device: str) -> None:
        self.present(device, open_=False)

    def pc_since(self, moment: datetime) -> bool:
        """Was any (enrolled) PC connected at some point since ``moment`` — or is one now?"""
        devices = self.devices()
        if any(self._connected(d) for d in devices):
            return True
        rows = self._db.query("SELECT device, at, open FROM duties_seen")
        seen = {r["device"]: (from_wire(r["at"]), r["open"]) for r in rows}
        return any(d in seen and (seen[d][1] or seen[d][0] >= moment) for d in devices)

    # --- the decisions ---------------------------------------------------------------------------------

    def state(self, kind: str, key: str) -> str | None:
        """None (nobody), ``pc`` / ``pc_done`` (the PC's), ``taken`` / ``sent`` / ``missed`` (the core's)."""
        with self._lock:
            self.handle_pc()
            rows = self._db.query("SELECT state FROM duties_done WHERE kind = ? AND key = ?", (kind, key))
            return rows[0]["state"] if rows else None

    def _set(self, kind: str, key: str, by: str, state: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO duties_done (kind, key, by, at, state) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(kind, key) DO UPDATE SET state = excluded.state, by = excluded.by,"
                # Codex 44.06: a reclaimed PC job is the core's (``jobs_in`` finds it); same owner keeps time
                " at = CASE WHEN by = excluded.by THEN at ELSE excluded.at END",
                (kind, key, by, to_wire(self._clock()), state),
            )

    def _pc_blocks(self, due: datetime, reclaim_after: timedelta | None) -> bool:
        """Does a PC stand in the core's way? Without ``reclaim_after``: any PC seen since ``due``. With it
        (Codex 19.19, only where a second delivery is harmless): a PC connected now, or one seen within the
        last ``reclaim_after`` — a PC that came and went without delivering does not block for ever."""
        if reclaim_after is None:
            return self.pc_since(due)
        if any(self._connected(d) for d in self.devices()):
            return True
        return self.pc_since(max(due, self._clock() - reclaim_after))

    def stale_claim(self, kind: str, key: str, reclaim_after: timedelta | None) -> bool:
        """Codex 19.20: a PC took the job (``pc``) but never reported it done and no PC is connected for
        ``reclaim_after`` since the claim — it may have crashed before delivering. Never for ``None``."""
        if reclaim_after is None or any(self._connected(d) for d in self.devices()):
            return False
        rows = self._db.query("SELECT state, at FROM duties_done WHERE kind = ? AND key = ?", (kind, key))
        return (
            bool(rows)
            and rows[0]["state"] == "pc"
            and from_wire(rows[0]["at"]) <= self._clock() - reclaim_after
        )

    def core_may(self, kind: str, key: str, due: datetime, reclaim_after: timedelta | None = None) -> bool:
        """Worth building: nobody has the job (or a stale PC claim, see ``stale_claim``) and no PC stands in
        the way (``_pc_blocks``) — ``take`` decides."""
        state = self.state(kind, key)
        free = state is None or (state == "pc" and self.stale_claim(kind, key, reclaim_after))
        return free and not self._pc_blocks(due, reclaim_after)

    def take(self, kind: str, key: str, due: datetime, reclaim_after: timedelta | None = None) -> bool:
        """The core takes the job before it sends anything — the PCs' waiting questions and reports first,
        then nobody may have it and no PC may have been there since ``due``. True if already the core's."""
        if not valid(kind, key):
            raise ValueError("unbekannte Aufgabe")
        with self._lock:
            current = self.state(kind, key)  # answers waiting questions first: an earlier ask wins
            stale = current == "pc" and self.stale_claim(kind, key, reclaim_after)
            if current is not None and not stale:
                return current in CORE_STATES
            if self._pc_blocks(due, reclaim_after):
                return False
            self._set(kind, key, "core", "taken")
            return True

    def finish(self, kind: str, key: str, state: str) -> None:
        """Move the core's job on: ``sending`` (right before an external send — a crash after it means
        „may have gone out“), back to ``taken`` (surely nothing went out), or over: ``sent`` / ``missed``."""
        if state not in ("sending", "taken", "sent", "missed"):
            raise ValueError("unbekannter Zustand")
        with self._lock:
            current = self.state(kind, key)
            if current is None or current in CORE_STATES:
                self._set(kind, key, "core", state)

    def checked_until(self, kind: str) -> datetime:
        """Every slot of ``kind`` up to here is settled (the PC's, over, or a ``taken`` job the core still
        tracks) — the next rounds look only at later ones. Starts at the system's first start."""
        rows = self._db.query("SELECT value FROM duties_meta WHERE key = ?", (f"checked:{kind}",))
        return from_wire(rows[0]["value"]) if rows else self.started

    def check(self, kind: str, until: datetime) -> None:
        """Move ``checked_until`` forward (never back)."""
        if until <= self.checked_until(kind):
            return
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO duties_meta (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"checked:{kind}", to_wire(until)),
            )

    def jobs_in(self, kind: str, state: str) -> list[str]:
        """The core's jobs of ``kind`` in ``state`` (e.g. ``sending``: a send that may have gone out)."""
        rows = self._db.query(
            "SELECT key FROM duties_done WHERE kind = ? AND by = 'core' AND state = ?", (kind, state)
        )
        return [r["key"] for r in rows]

    def open_jobs(self, kind: str) -> list[str]:
        """The core's jobs of ``kind`` that are taken but not yet over."""
        rows = self._db.query(
            "SELECT key FROM duties_done WHERE kind = ? AND by = 'core' AND state = 'taken'", (kind,)
        )
        return [r["key"] for r in rows]

    # --- what the PCs send -------------------------------------------------------------------------------

    def _rows(self, tool: str) -> list[Any]:
        return self._db.query(
            "SELECT device, envelope_id, payload FROM core_inbox WHERE handled_at IS NULL"
            " AND kind = 'command' AND json_extract(payload, '$.tool') = ? ORDER BY rowid",
            (tool,),
        )

    def _handled(self, row: Any) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE core_inbox SET handled_at = ? WHERE device = ? AND envelope_id = ?",
                (to_wire(self._clock()), row["device"], row["envelope_id"]),
            )

    @staticmethod
    def _args(row: Any) -> dict[str, Any]:
        try:
            payload = json.loads(row["payload"]) or {}
        except ValueError:
            payload = {}
        return payload.get("args") if isinstance(payload.get("args"), dict) else {}

    def handle_pc(self) -> int:
        """Questions (``duty.ask``) and reports (``duty.done``) from the PCs, in the order they came — called
        when a message arrives and before every decision. Malformed ones are dropped with a log line."""
        with self._lock:
            done = 0
            for row in self._rows(TOOL):
                args = self._args(row)
                kind, key = args.get("kind"), args.get("key")
                if not valid(kind, key):
                    logger.warning("Erledigt-Meldung vom PC unlesbar — verworfen")
                else:
                    rows = self._db.query(
                        "SELECT state FROM duties_done WHERE kind = ? AND key = ?", (kind, key)
                    )
                    if not rows or rows[0]["state"] in PC_STATES:
                        self._set(kind, key, _pc(row["device"]), "pc_done")
                    else:  # the core's own jobs stay the core's — the PC delivered it too: a conflict
                        self._conflict(row["device"], kind, key, rows[0]["state"])
                self._handled(row)
                done += 1
            for row in self._rows(ASK):
                args = self._args(row)
                kind, key, nonce = args.get("kind"), args.get("key"), args.get("nonce")
                if valid(kind, key) and valid_nonce(nonce) and row["device"] in self.devices():
                    rows = self._db.query(
                        "SELECT state, by FROM duties_done WHERE kind = ? AND key = ?", (kind, key)
                    )
                    if not rows:
                        self._set(kind, key, _pc(row["device"]), "pc")  # nobody had it: THIS PC's now
                        owner = "pc"
                    else:
                        # Codex 44.09: only the claiming PC delivers ("pc" = a claim from before devices
                        # were recorded); another PC, or a job already done, hears "core" = not yours (done)
                        mine = rows[0]["by"] in (_pc(row["device"]), "pc")
                        owner = "pc" if rows[0]["state"] == "pc" and mine else "core"
                    self._put(
                        row["device"], ANSWER, {"kind": kind, "key": key, "nonce": nonce, "owner": owner}
                    )
                else:
                    logger.warning("Frage vom PC unlesbar — verworfen")
                self._handled(row)
                done += 1
            return done

    def _conflict(self, device: str, kind: str, key: str, core_state: str) -> None:
        """Written down once per device. The message goes into the durable outbox BEFORE the row: a crash in
        between only sends it once more (the PC keeps it by kind + key), never not at all. A device no longer
        enrolled hears nothing."""
        known = self._db.query(
            "SELECT 1 FROM duties_conflicts WHERE kind = ? AND key = ? AND device = ?", (kind, key, device)
        )
        if known:
            return
        logger.warning(f"Abgleich: {kind} {key} lieferte der PC, obwohl es dem Server gehörte ({core_state})")
        if device in self.devices():
            self._put(device, CONFLICT, {"kind": kind, "key": key, "core_state": core_state})
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO duties_conflicts (kind, key, device, core_state, at)"
                " VALUES (?,?,?,?,?)",
                (kind, key, device, core_state, to_wire(self._clock())),
            )

    def conflicts(self) -> list[dict[str, Any]]:
        rows = self._db.query("SELECT * FROM duties_conflicts ORDER BY at")
        return [dict(r) for r in rows]

    def _put(self, device: str, tool: str, args: dict[str, Any]) -> None:
        command_id = f"duty-{uuid.uuid4().hex}"
        self._outbox.put(device, "command", {
            "id": command_id, "tool": tool, "args": args, "target": "desktop", "job_id": None,
            "idempotency_key": command_id,
            "provenance": [{"source": "system", "ref": "core", "ts": _stamp(self._clock())}],
        })  # fmt: skip
