"""The budget and protected-config watch (PLAN §15).

* **Spar-Modus reminder:** while ``budget.yaml`` puts Ace into Spar-Modus (sum over ``cap_eur`` or the file
  broken/missing), Noah hears it once per Berlin day from ``REMIND_HOUR`` on — on EVERY channel (Telegram,
  HUD, voice), each tracked on its own: a channel that failed is tried again next round, one that worked is
  done for the day. A send cut by a crash counts as not sent (it may come twice; cut just before midnight,
  that day's reminder can be missed — the next day's comes as usual).
  The text is built from fixed words and numbers only — never from the file's content or an error message.
  The status bar shows Spar-Modus red the whole time (``budget_status``).
* **Protected config audit:** ``policy.yaml``, ``budget.yaml``, ``connectors.yaml``, ``connector_prices.yaml``
  and ``providers.yaml`` are never written by Ace. Every change the watch OBSERVES lands in the audit log with
  its old and new fingerprint; a file that cannot be read is logged as such and the others are still checked.
  It looks at start, every minute, and — on Windows, while Ace runs — at once on every write/rename the
  folder reports (``ReadDirectoryChangesW``, plan-audit 1.110), so a quick edit-and-undo is seen too. Honest
  limits: changes while Ace is off, and two writes faster than one look (a few ms), are not each seen.

Both are deterministic code: no model decides anything here.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import sys
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ace_kernel.clock import to_wire
from ace_kernel.connectors import monthly_budget
from ace_kernel.db import Database
from loguru import logger

BERLIN = ZoneInfo("Europe/Berlin")
REMIND_HOUR = 9
EVERY_S = 60.0
SEND_TIMEOUT_S = 30.0
SENDING_LEASE = timedelta(minutes=10)  # a send that never finished (crash) counts as not sent after this
PROTECTED = ("policy.yaml", "budget.yaml", "connectors.yaml", "connector_prices.yaml", "providers.yaml")
MISSING = "fehlt"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS config_fingerprints (
    name   TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS config_changes (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT NOT NULL,
    kind    TEXT NOT NULL,
    before  TEXT NOT NULL,
    after   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS budget_reminders_v2 (
    day     TEXT NOT NULL,
    channel TEXT NOT NULL,
    state   TEXT NOT NULL,      -- 'sending' | 'sent'
    at      TEXT NOT NULL,
    PRIMARY KEY (day, channel)
);
"""


def budget_status(config: Path) -> dict[str, Any]:
    """For the status bar and the reminder: Spar-Modus and why — fixed words and numbers only (the file's
    content or a parser message never leaves this function, Codex)."""
    budget = monthly_budget(config / "budget.yaml")
    if not budget.valid:
        reason = "budget.yaml fehlt oder ist ungültig"
    else:
        reason = f"{budget.total_eur:.2f} € von {budget.cap_eur:.2f} €"
        if budget.spar:
            reason += (
                ", Limit überschritten"  # 50.004 € shows as 50.00 € — the words say what the numbers hide
            )
    return {"spar": budget.spar, "reason": reason}


def fingerprint(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return MISSING
    except OSError as exc:  # unreadable: a state of its own, never a reason to skip the other files
        return f"unlesbar:{exc.errno or 0}"


def reminder_text(reason: str) -> str:
    return (
        f"Ace ist im Spar-Modus ({reason}): alles mit Kosten ist gesperrt, Gratis läuft weiter. "
        "Bitte config/budget.yaml prüfen — Positionen korrigieren oder cap_eur selbst anheben."
    )


_ERROR_NOTIFY_ENUM_DIR = 1022


def watch_folder(folder: Path, on_change: Callable[[], None], halt: threading.Event) -> None:
    """Windows: call ``on_change`` the moment the folder reports any write/rename/delete in it (or lost
    track — buffer overflow). No name filter: Windows may report a file by its 8.3 short name (Codex r3),
    and the fingerprint check ignores everything unchanged anyway. Blocks until ``halt``; raises if the
    folder is unwatchable."""
    import pywintypes
    import win32con
    import win32event
    import win32file

    handle = win32file.CreateFile(
        str(folder),
        0x0001,  # FILE_LIST_DIRECTORY
        win32con.FILE_SHARE_READ | win32con.FILE_SHARE_WRITE | win32con.FILE_SHARE_DELETE,
        None,
        win32con.OPEN_EXISTING,
        win32con.FILE_FLAG_BACKUP_SEMANTICS | win32con.FILE_FLAG_OVERLAPPED,
        None,
    )
    overlapped = pywintypes.OVERLAPPED()
    overlapped.hEvent = win32event.CreateEvent(None, True, False, None)
    buffer = win32file.AllocateReadBuffer(64 * 1024)
    what = (
        win32con.FILE_NOTIFY_CHANGE_FILE_NAME
        | win32con.FILE_NOTIFY_CHANGE_LAST_WRITE
        | win32con.FILE_NOTIFY_CHANGE_SIZE
        | win32con.FILE_NOTIFY_CHANGE_SECURITY
    )
    pending = False
    try:
        while not halt.is_set():
            win32event.ResetEvent(overlapped.hEvent)
            try:
                win32file.ReadDirectoryChangesW(handle, buffer, False, what, overlapped)
            except pywintypes.error as exc:
                if exc.winerror != _ERROR_NOTIFY_ENUM_DIR:
                    raise
                on_change()  # overflow already at submission (Codex r4): look, then arm again
                halt.wait(0.05)
                continue
            pending = True
            while win32event.WaitForSingleObject(overlapped.hEvent, 250) == win32event.WAIT_TIMEOUT:
                if halt.is_set():
                    return  # the finally cancels and waits for the read before the buffer goes
            try:
                win32file.GetOverlappedResult(handle, overlapped, True)
            except pywintypes.error as exc:
                if exc.winerror != _ERROR_NOTIFY_ENUM_DIR:  # overflow as an error (Codex r1): just look
                    raise
            finally:
                pending = False
            on_change()  # what changed does not matter (also not on overflow): the look covers all five
    finally:
        if pending:  # Windows may still write into buffer/overlapped until the cancel completes (Codex r1)
            with contextlib.suppress(pywintypes.error):
                win32file.CancelIo(handle)
                win32file.GetOverlappedResult(handle, overlapped, True)  # ERROR_OPERATION_ABORTED expected
        handle.Close()


def _name(channel: Callable[..., Any]) -> str:
    return str(getattr(channel, "__name__", "") or repr(channel))[:60]


class Watchdog:
    def __init__(
        self,
        db: Database,
        config: Path,
        audit: Any,
        channels: list[Callable[[str], Awaitable[Any]]],
        *,
        killswitch: Any,
        clock: Callable[[], datetime] | None = None,
        every_s: float = EVERY_S,
        send_timeout_s: float = SEND_TIMEOUT_S,
        evidence: Path | None = None,
        evidence_store: Any = None,
    ) -> None:
        #: the evidence FILE (``data/evidence.db``) — expired records go every round, key or no key (§12)
        self._evidence = evidence
        #: the kernel's open store, if it has the key: its purge also removes records whose dates were moved
        #: in the file (Codex 1.60 r6) — the keyless file purge is the fallback
        self._evidence_store = evidence_store
        self._db = db
        self._db.script(_SCHEMA)
        self._config = config
        self._audit = audit
        self._channels = channels
        self._kill = killswitch
        self._clock = clock or (lambda: datetime.now(UTC))
        self._every = every_s
        self._timeout = send_timeout_s
        self._stop = asyncio.Event()
        self._reminding: asyncio.Task[int] | None = None
        # the folder watcher and the minute round both look: one at a time, or a change is logged twice
        self._looking = threading.Lock()
        self._halt = threading.Event()
        self._watcher: threading.Thread | None = None

    # --- protected config ---------------------------------------------------------------------------------
    def check_config(self) -> list[str]:
        """Compare every protected file with its last fingerprint; each observed change → an audit entry.

        The new fingerprint and the pending audit entry are stored in ONE transaction (an outbox); the entry
        goes to the audit log afterwards and is removed only then. A crash in between sends it at the next
        look — possibly twice, never lost, and a later return to the old state is a change again (Codex)."""
        with self._looking:
            return self._check_config()

    def _check_config(self) -> list[str]:
        known = {r["name"]: r["sha256"] for r in self._db.query("SELECT * FROM config_fingerprints")}
        changed: list[str] = []
        for name in PROTECTED:
            now = fingerprint(self._config / name)
            before = known.get(name)
            if before == now:
                continue
            try:
                with self._db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO config_fingerprints (name, sha256) VALUES (?, ?) "
                        "ON CONFLICT(name) DO UPDATE SET sha256=excluded.sha256",
                        (name, now),
                    )
                    conn.execute(
                        "INSERT INTO config_changes (name, kind, before, after) VALUES (?, ?, ?, ?)",
                        (name, "config.baseline" if before is None else "config.changed", before or "", now),
                    )
            except Exception as exc:  # noqa: BLE001 — one file's trouble never hides the others
                logger.warning(f"Konfig-Prüfung {name}: {type(exc).__name__}")
                continue
            if before is not None:
                changed.append(name)
        self._flush_changes()
        return changed

    def _flush_changes(self) -> None:
        """Pending observations → the audit log, oldest first; each removed only after it was appended."""
        for row in self._db.query("SELECT * FROM config_changes ORDER BY id"):
            try:
                self._audit.append(
                    kind=row["kind"],
                    domain="config",
                    actor="system",
                    payload={
                        "file": row["name"],
                        "before": row["before"][:24],
                        "after": row["after"][:24],
                        "observation": row[
                            "id"
                        ],  # the same id twice = a replay after a crash, not a new change
                    },
                )
            except Exception as exc:  # noqa: BLE001 — stays pending: the next look appends it
                logger.warning(f"Konfig-Änderung nicht im Audit-Log: {type(exc).__name__}")
                return
            with self._db.transaction() as conn:
                conn.execute("DELETE FROM config_changes WHERE id=?", (row["id"],))

    # --- Spar-Modus ----------------------------------------------------------------------------------------
    def _today(self) -> str | None:
        local = self._clock().astimezone(BERLIN)
        return local.date().isoformat() if local.hour >= REMIND_HOUR else None

    def _claim(self, day: str, channel: str) -> bool:
        """This channel still owes today's reminder: claim it (a stale 'sending' of a crash is re-claimed)."""
        now = self._clock()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT state, at FROM budget_reminders_v2 WHERE day=? AND channel=?", (day, channel)
            ).fetchone()
            if row is not None and (
                row["state"] == "sent" or now - datetime.fromisoformat(row["at"]) < SENDING_LEASE
            ):
                return False
            conn.execute(
                "INSERT INTO budget_reminders_v2 (day, channel, state, at) VALUES (?, ?, 'sending', ?) "
                "ON CONFLICT(day, channel) DO UPDATE SET state='sending', at=excluded.at",
                (day, channel, to_wire(now)),
            )
        return True

    def _settle(self, day: str, channel: str, sent: bool) -> None:
        with self._db.transaction() as conn:
            if sent:
                conn.execute(
                    "UPDATE budget_reminders_v2 SET state='sent' WHERE day=? AND channel=?", (day, channel)
                )
            else:
                conn.execute("DELETE FROM budget_reminders_v2 WHERE day=? AND channel=?", (day, channel))

    async def remind(self) -> int:
        """Spar-Modus → today's reminder on every channel that still owes it; returns how many got it now."""
        status = budget_status(self._config)
        day = self._today()
        if not status["spar"] or day is None or self._kill.is_set():
            return 0
        text = reminder_text(status["reason"])
        reached = 0
        seen: set[str] = set()
        for channel in self._channels:
            name = _name(channel)  # stable over restarts (the function's name: voice, HUD, "Telegram")
            while name in seen:
                name += "+"
            seen.add(name)
            if self._today() != day:  # the Berlin day turned during this round: that day is over (Codex)
                break
            if self._kill.is_set() or self._stop.is_set() or not self._claim(day, name):
                continue
            sent = False
            try:
                # contract: a channel returns False (or raises) when nothing was delivered (Telegram unpaired)
                result = await asyncio.wait_for(channel(text), self._timeout)
                sent = result is not False
            except Exception as exc:  # noqa: BLE001 — Telegram down: the others still say it, it comes again
                logger.warning(f"Spar-Modus-Erinnerung nicht über {name}: {type(exc).__name__}")
            finally:
                with contextlib.suppress(Exception):
                    self._settle(day, name, sent)  # cancelled/failed → released: tried again next round
            reached += sent
        return reached

    # --- loop ----------------------------------------------------------------------------------------------
    async def round(self) -> None:
        try:
            changed = await asyncio.to_thread(self.check_config)
            if changed:
                logger.info(f"Geschützte Konfiguration geändert: {', '.join(changed)} (im Audit-Log)")
        except Exception as exc:  # noqa: BLE001 — a broken check must not stop the reminder
            logger.warning(f"Konfig-Prüfung fehlgeschlagen: {type(exc).__name__}")
        if self._evidence_store is not None:  # with the key: expired AND tampered records go (1.60)
            try:
                await asyncio.to_thread(self._evidence_store.purge)
            except Exception as exc:  # noqa: BLE001 — the keyless purge below still runs
                logger.warning(f"Belege prüfen fehlgeschlagen: {type(exc).__name__}")
        if self._evidence is not None:  # 90 days even when nothing new is written or the key is gone (1.60)
            from ace_kernel.evidence import purge_file

            try:
                await asyncio.to_thread(purge_file, self._evidence, self._clock())
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"Belege aufräumen fehlgeschlagen: {type(exc).__name__}")
        # the reminder runs on its own: slow channels never stretch the config looks (Codex)
        if self._reminding is None or self._reminding.done():
            self._reminding = asyncio.create_task(self.remind())

    def _observed(self) -> None:
        """The folder reported a change to a protected file: look now, not at the next minute."""
        try:
            changed = self.check_config()
            if changed:
                logger.info(f"Geschützte Konfiguration geändert: {', '.join(changed)} (im Audit-Log)")
        except Exception as exc:  # noqa: BLE001 — the minute round still looks
            logger.warning(f"Konfig-Prüfung fehlgeschlagen: {type(exc).__name__}")

    def _watch(self) -> None:
        try:
            watch_folder(self._config, self._observed, self._halt)
        except Exception as exc:  # noqa: BLE001 — folder gone/unwatchable: the minute round stays
            logger.warning(f"Konfig-Ordner-Wächter aus, nur noch jede Minute: {type(exc).__name__}")

    def start_watcher(self) -> None:
        if sys.platform != "win32" or self._watcher is not None:
            return
        try:
            self._watcher = threading.Thread(target=self._watch, name="config-watch", daemon=True)
            self._watcher.start()
        except Exception as exc:  # noqa: BLE001 — no thread: the minute round still runs (Codex r1)
            self._watcher = None
            logger.warning(f"Konfig-Ordner-Wächter nicht gestartet: {type(exc).__name__}")

    async def run(self) -> None:
        self.start_watcher()
        try:
            while not self._stop.is_set():
                await self.round()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), self._every)
        finally:
            # also when cancelled: the watcher is gone before the database/audit it uses close (Codex r1/r2) —
            # no time limit (a look takes milliseconds), and a second cancel waits for it too, then propagates
            self._halt.set()
            if self._watcher is not None:
                joined = asyncio.ensure_future(asyncio.to_thread(self._watcher.join))
                interrupted = False
                while not joined.done():
                    try:
                        await asyncio.shield(joined)
                    except asyncio.CancelledError:
                        interrupted = True
                if interrupted:
                    raise asyncio.CancelledError

    def stop(self) -> None:
        self._stop.set()
        self._halt.set()  # the watcher thread ends within a quarter second
        if self._reminding is not None:
            self._reminding.cancel()  # a pending send is released (finally) and comes again later
