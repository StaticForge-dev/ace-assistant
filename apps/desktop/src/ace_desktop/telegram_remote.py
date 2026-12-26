"""Telegram through the core, the PC's half.

* ``TelegramRoute`` is what every announcement channel, the approval questions and the ``telegram.send_noah``
  tool use as their "bot" (same duck type as ``ace_core.telegram.TelegramBot``: ``owner``, ``send``,
  ``ask``): the PC's own bot until the core says ITS bot exists (``telegram.active``), then the link —
  ``telegram.send`` / ``telegram.ask`` commands to the core, durable in the link outbox (sent on the next
  connection when the core is away). Only one poller may run: the PC's bot is stopped, and only once its
  last poll has ended the PC confirms (``telegram.handover`` with where its bot stopped reading) — the core
  starts polling there, after that.
* ``TelegramRemote`` handles what the core hands over: ``telegram.text`` → the same answer path as a message
  the PC's bot received (reflex/kernel, brain, approval offers), ``telegram.decision`` → the bound approval,
  ``telegram.stop`` / ``telegram.release`` → Noah's Not-Aus and its release (at once, in the link's
  dispatch — never behind a slow answer). A release names the newest stop triggered on THIS PC that the core
  knew when Noah pressed /weiter (the PC reports each one) — a newer local stop holds (atomic, no clocks).
  Answers go back as ``command_result`` (``answer``), the core sends them to Noah.
* **Part 2 (the core answers some itself):** a reminder the core's clock sends by Telegram comes here as
  ``telegram.announce`` — said by voice/HUD only (never a second Telegram), dropped when stale or while the
  Not-Aus holds. „Was steht heute an?“ comes as ``telegram.agenda`` with the core's entries: the answer joins
  them with this PC's calendar. The PC tells the core its Privat-Modus (``telegram.private``) on every change
  and whenever the core announces its bot — in Privat-Modus the core never asks Groq.
* **At most once**, like the bot: a message is marked handled BEFORE it runs. One that was running when Ace
  stopped is not repeated (it may have half-run) — Noah hears which one, and can send it again.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from ace_kernel.db import Database
from loguru import logger

CORE = "core"
MAX_TEXT = 4000  # Telegram allows 4096 characters
_REF = re.compile(r"[0-9a-f]{32}")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_route (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS telegram_running (envelope_id TEXT PRIMARY KEY, text TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS telegram_replies (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL);
"""
INTERRUPTED = (
    "Beim letzten Neustart ist diese Nachricht nicht fertig geworden: „{text}“ — "
    "bitte nochmal schicken, wenn sie noch gilt."
)
NOT_REACHED = (
    "Diese Nachricht kam beim Wechsel zwischen PC und Server nicht mehr dran: „{text}“ — "
    "bitte nochmal schicken, wenn sie noch gilt."
)
#: an announcement from the core that arrives later than this is old news (the PC was asleep): not said
ANNOUNCE_FRESH = timedelta(minutes=10)
INTERRUPTED_PRESS = (
    "Beim letzten Neustart wurde ein Freigabe-Knopfdruck unterbrochen — ob die Aktion lief, steht in Ace-OS "
    "(Audit). Bitte nicht einfach wiederholen."
)


async def _with_http(http: Any, call: Callable[[Any], Awaitable[Any]]) -> Any:
    """The local bot needs an aiohttp session; callers without one (recovery) get a short-lived one."""
    if http is not None:
        return await call(http)
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        return await call(session)


def _stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TelegramRoute:
    def __init__(self, db: Database, link: Any = None, local: Any = None) -> None:
        self._db = db
        self._link = link  # LinkClient (its durable ``outbox``) — None: not enrolled at a core
        self.local = local  # the PC's own TelegramBot, while it polls
        db.script(_SCHEMA)

    def attach(self, link: Any) -> None:
        """The link once it is built (it needs the remote handler first, which needs this route)."""
        self._link = link

    @property
    def on_core(self) -> bool:
        """The core announced that its bot polls. Kept even without a link (config or token missing): the
        core goes on polling, so the PC must not — only the core's own „off“ (a core started without its
        bot) ends it, the one coordinated way (Codex: ownership survives a lost transport)."""
        rows = self._db.query("SELECT value FROM telegram_route WHERE key='on_core'")
        return bool(rows) and rows[0]["value"] == "1"

    def set_on_core(self, on: bool) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO telegram_route (key, value) VALUES ('on_core', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if on else "0",),
            )

    @property
    def owner(self) -> Any:
        """Paired? Through the core: the core's bot knows Noah's chat (it drops what it cannot deliver)."""
        if self.on_core:
            return CORE
        return getattr(self.local, "owner", None) if self.local is not None else None

    def _put(self, tool: str, args: dict[str, Any]) -> None:
        command_id = f"pc-{uuid.uuid4().hex}"
        origin = [{"source": "system", "ref": "telegram", "ts": _stamp()}]
        self._link.outbox.put(CORE, "command", {
            "id": command_id, "tool": tool, "args": args, "target": "core", "job_id": None,
            "idempotency_key": command_id, "provenance": origin,
        })  # fmt: skip

    async def send(self, http: Any, text: str) -> bool:
        if self.on_core and self._link is None:
            return False  # the core polls, but the link is gone: nothing can go out from here
        if self.on_core:
            await asyncio.to_thread(self._put, "telegram.send", {"text": text[:MAX_TEXT]})
            return True  # durable in the link outbox: the core sends it (now, or once it is reachable)
        if self.local is not None:
            return bool(await _with_http(http, lambda h: self.local.send(h, text)))
        return False

    async def ask(self, http: Any, text: str, ref: str) -> bool:
        if self.on_core and self._link is None:
            return False
        if self.on_core:
            if not _REF.fullmatch(ref) or len(text) > MAX_TEXT:
                return False  # a question with buttons is sent whole or not at all (as TelegramBot.ask)
            await asyncio.to_thread(self._put, "telegram.ask", {"text": text, "ref": ref})
            return True
        if self.local is not None:
            return bool(await _with_http(http, lambda h: self.local.ask(h, text, ref)))
        return False


class TelegramRemote:
    def __init__(
        self,
        db: Database,
        route: TelegramRoute,
        *,
        answer: Callable[..., Awaitable[str | None]],  # (text) or (text, research=…) — 19.16
        decide: Callable[[str, str], Awaitable[str]],
        stop: Callable[[str], None],
        release: Callable[[str], str],
        on_active: Callable[[bool], Awaitable[None]] | None = None,
        killswitch: Any = None,
        announce: Callable[[str], Awaitable[Any]] | None = None,
        agenda: Callable[[date, list[dict[str, Any]]], str] | None = None,
        private: Callable[[], bool] | None = None,
    ) -> None:
        self._db = db
        self._route = route
        self._answer = answer
        self._decide = decide
        self._stop_ace = stop  # must trigger the kill switch as ``relayed`` (it came from the core)
        self._release = release  # (newest local stop the core knew) → answer; atomic in the kill switch
        self._on_active = on_active
        self._kill = killswitch
        self._announce = announce  # voice + HUD, never Telegram (the core sent that already)
        self._agenda = agenda  # (the asked date, the core's entries) → the joined answer
        self._private = private
        self._private_lock = threading.Lock()  # (revision, state) change together — listener vs snapshot
        self._private_run = uuid.uuid4().hex[:12]
        self._private_rev = 0
        self._announcing: set[asyncio.Task[Any]] = set()
        self._halting = 0  # a telegram.stop is being applied: no announcement starts meanwhile
        self._wake = asyncio.Event()
        self._stopped = asyncio.Event()
        self._switching: asyncio.Task[None] | None = None
        db.script(_SCHEMA)
        if killswitch is not None:  # every stop here: the core learns the newest local one (for /weiter)
            killswitch.register("telegram-stop-seen", self._report_stops)

    def _report_stops(self) -> None:
        """Tell the core which local stop is the newest (``KillSwitch.last_local_stop``). A /weiter carries
        what the core knew then — the PC never lets it lift a stop that came after (Codex: no clocks)."""
        if self._kill is None or not self._route.on_core:
            return
        try:
            self._route._put("telegram.stop_seen", {"seen": self._kill.last_local_stop})  # noqa: SLF001
        except Exception:  # noqa: BLE001 — unknown to the core = a /weiter keeps the stop (safe side)
            logger.exception("Not-Aus-Stand nicht an den Server gemeldet")

    def report_private(self, on: bool | None = None) -> None:
        """Privat-Modus to the core (only while it polls) with this run's revision. A switch (``on`` given,
        from ``VoiceState``'s listener) counts the revision up ALWAYS — also while the PC polls itself, so a
        later snapshot is never older than the state (Codex round 4); a snapshot reads the state itself.
        Called only in the event loop, where ``VoiceState.private`` is assigned too: revision and state
        cannot interleave. Unknown on the core counts as on — a lost report only costs Groq answers."""
        with self._private_lock:
            if on is not None:
                self._private_rev += 1
                state = bool(on)
            else:
                state = bool(self._private()) if self._private is not None else True
            rev = self._private_rev
        if not self._route.on_core or self._route._link is None:  # noqa: SLF001
            return
        report = {"on": state, "rev": f"{self._private_run}:{rev}"}
        try:
            self._route._put("telegram.private", report)  # noqa: SLF001
        except Exception:  # noqa: BLE001 — the core keeps its last state (or „on“)
            logger.exception("Privat-Modus nicht an den Server gemeldet")

    def _announce_now(self, args: dict[str, Any]) -> None:
        """A reminder the core already sent by Telegram: voice/HUD here — not when stale or stopped (checked
        again right before it is said: the task runs after the dispatch)."""
        text = args.get("text")
        announce = self._announce
        if announce is None or not isinstance(text, str) or not text.strip():
            return
        try:
            at = datetime.fromisoformat(str(args.get("at")).replace("Z", "+00:00"))
        except ValueError:
            return
        if at.tzinfo is None:
            return

        def fresh() -> bool:  # the Not-Aus on this PC holds; one that came while the PC was off is old news
            stopped = self._halting > 0 or (self._kill is not None and self._kill.is_set())
            return not stopped and abs(datetime.now(UTC) - at) <= ANNOUNCE_FRESH

        if not fresh():
            return

        async def say() -> None:
            from ace_kernel.reminders import run_unless

            # any Not-Aus — from the core or pressed here — while it is being prepared or said ends it
            await run_unless(announce(text[:MAX_TEXT]), lambda: not fresh())

        task = asyncio.create_task(say())  # never hold up the link's dispatch
        self._announcing.add(task)
        task.add_done_callback(self._announcing.discard)

    # --- in the link's dispatch (before the ack): the quick ones, never stored ----------------------------

    async def immediate(self, command_id: str, tool: str, args: dict[str, Any]) -> bool:
        """True = handled here (stop, release, active). Raises on a failure: the link closes, the core resends
        (stop/release/active are idempotent)."""
        if tool == "telegram.stop":
            self._halting += 1  # at once, before the worker thread: nothing pending may still speak
            for task in list(self._announcing):
                task.cancel()
            try:
                await asyncio.to_thread(self._stop_ace, "Telegram /stop")
            finally:
                self._halting -= 1
            return True
        if tool == "telegram.announce":
            self._announce_now(args)
            return True
        if tool == "telegram.release":
            seen = args.get("seen")
            text = await asyncio.to_thread(self._release, seen if isinstance(seen, str) else "")
            await asyncio.to_thread(self._result, command_id, text)
            return True
        if tool == "telegram.active":
            on = args.get("on") is True
            if on:
                await asyncio.to_thread(self._route.set_on_core, True)
            else:  # back to the PC: the core's reading position and the PC's turn in ONE transaction (Codex)
                offset = args.get("offset")
                await asyncio.to_thread(self._take_turn, offset if isinstance(offset, int) else None)
            logger.info(
                "Telegram läuft jetzt auf dem Server" if on else "Server meldet: dort läuft kein Telegram-Bot"
            )
            if on:
                await asyncio.to_thread(self._report_stops)  # a restarted PC counts anew: the core hears it
                self.report_private()  # and its Privat-Modus — in the loop, like every switch of it
            previous = self._switching  # stopping the PC's bot can take a while: never in the dispatch
            self._switching = asyncio.create_task(self._switch(on, args, previous))
            return True
        return False

    def _take_turn(self, offset: int | None) -> None:
        """The PC polls again — starting where the core's bot stopped reading (never backwards). Offset and
        turn are written together: a crash can never leave the PC polling from an old position."""
        self._db.script(
            "CREATE TABLE IF NOT EXISTS telegram_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        )
        current = self._offset() or 0
        with self._db.transaction() as conn:
            if offset is not None and offset > current:
                conn.execute(
                    "INSERT INTO telegram_state (key, value) VALUES ('offset', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(offset),),
                )
            conn.execute(
                "INSERT INTO telegram_route (key, value) VALUES ('on_core', '0')"
                " ON CONFLICT(key) DO UPDATE SET value='0'"
            )

    def _offset(self) -> int | None:
        """Where the PC's own bot stopped reading — the core starts there (no update is fetched twice)."""
        try:
            rows = self._db.query("SELECT value FROM telegram_state WHERE key='offset'")
        except Exception:  # noqa: BLE001 — the PC never polled: no table
            return None
        try:
            return int(rows[0]["value"]) if rows else None
        except ValueError:
            return None

    async def _switch(self, on: bool, args: dict[str, Any], previous: asyncio.Task[None] | None) -> None:
        if previous is not None:
            with contextlib.suppress(Exception):
                await previous
        try:
            if self._on_active is not None:
                await self._on_active(on)  # on: returns once the PC's bot has finished and stopped
            if on and self._route.on_core:
                handover: dict[str, Any] = {"activation": args.get("activation")}
                if (mine := await asyncio.to_thread(self._offset)) is not None:
                    handover["offset"] = mine
                await asyncio.to_thread(self._route._put, "telegram.handover", handover)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001 — the next connection announces again
            logger.warning(f"Telegram-Übergabe an den Server gestört ({type(exc).__name__})")

    def wake(self) -> None:
        self._wake.set()

    # --- stored ones: text + decisions, in order, at most once ------------------------------------------

    def _result(self, command_id: str, answer: str | None) -> None:
        link = self._route._link  # noqa: SLF001 — the same outbox the route writes to
        if link is None:
            return
        link.outbox.put(CORE, "command_result", {
            "command_id": command_id, "status": "ok", "result": {"answer": (answer or "")[:MAX_TEXT]},
        })  # fmt: skip

    def _pending(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT envelope_id, payload FROM core_inbox WHERE handled_at IS NULL AND kind = 'command'"
            " AND json_extract(payload, '$.tool')"
            " IN ('telegram.text', 'telegram.decision', 'telegram.notice', 'telegram.agenda')"
            " ORDER BY rowid"
        )
        return [dict(r) for r in rows]

    def _claim(self, envelope_id: str, text: str) -> bool:
        """Mark handled + remember it is running — in one transaction, before anything runs."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE core_inbox SET handled_at = ?, payload = '{}'"
                " WHERE envelope_id = ? AND handled_at IS NULL",
                (_stamp(), envelope_id),
            )
            if cursor.rowcount != 1:
                return False
            conn.execute(
                "INSERT OR REPLACE INTO telegram_running (envelope_id, text) VALUES (?, ?)",
                (envelope_id, text),
            )
            return True

    def _finished(self, envelope_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM telegram_running WHERE envelope_id = ?", (envelope_id,))

    async def recover(self) -> None:
        """Messages that were running when Ace stopped: neither repeated nor silently dropped. Also what the
        PC's own bot had fetched but not finished when the core took over (it never starts again here)."""
        if self._route.on_core and self._route.local is None:
            await self._reconcile_local()
        rows = self._db.query("SELECT envelope_id, text FROM telegram_running")
        for row in rows:
            notice = (
                INTERRUPTED_PRESS if row["text"] == "\0press" else INTERRUPTED.format(text=row["text"][:120])
            )
            try:
                delivered = await self._route.send(None, notice)
            except Exception as exc:  # noqa: BLE001 — kept: the next start tries again
                logger.warning(f"Hinweis auf unterbrochene Telegram-Nachricht fehlt ({type(exc).__name__})")
                delivered = False
            if delivered:  # only now: the notice is out (or durable in the link outbox)
                self._finished(row["envelope_id"])

    async def _reconcile_local(self) -> None:
        """The PC's bot stopped for good (the core polls) with messages still in its own inbox — e.g. Ace
        crashed during the handover. Nothing of it is run (at most once beats twice, Codex): a /stop from
        Noah's chat holds at once and first; everything else from his chat gets a notice through the core
        („nicht mehr drangekommen — bitte nochmal schicken“, /weiter included). A row goes only once its
        notice is out; a crash in between can only repeat a notice."""
        try:
            rows = self._db.query("SELECT update_id, message FROM telegram_inbox ORDER BY update_id")
            owner_rows = self._db.query("SELECT value FROM telegram_state WHERE key='owner_chat_id'")
        except Exception:  # noqa: BLE001 — the PC never polled
            return
        owner = int(owner_rows[0]["value"]) if owner_rows else None
        parsed = []
        for row in rows:
            try:
                message = json.loads(row["message"]) or {}
            except ValueError:
                message = {}
            chat = message.get("chat") or {}
            mine = owner is not None and chat.get("id") == owner and chat.get("type") == "private"
            pressed = isinstance(message.get("callback_query"), dict)
            text = message.get("text") if isinstance(message.get("text"), str) else ""
            parsed.append((row["update_id"], mine, pressed, text.strip()))
        if any(mine and text in ("/stop", "/stopp") for _, mine, _, text in parsed):
            await asyncio.to_thread(self._stop_ace, "Telegram /stop")  # safety first, before any notice
        for update_id, mine, pressed, text in parsed:
            notice = None
            if pressed:
                notice = INTERRUPTED_PRESS
            elif mine and text and text not in ("/stop", "/stopp"):
                notice = NOT_REACHED.format(text=text[:120])
            if notice is not None and not await self._route.send(None, notice):
                return  # no way out yet: kept, the next start tries again
            with self._db.transaction() as conn:
                conn.execute("DELETE FROM telegram_inbox WHERE update_id = ?", (update_id,))

    def _joined_agenda(self, args: dict[str, Any]) -> str:
        try:
            day = date.fromisoformat(str(args.get("date")))
        except ValueError:
            return "Das hat gerade nicht geklappt — bitte nochmal versuchen."
        entries = args.get("entries") if isinstance(args.get("entries"), list) else []
        clean = [
            e
            for e in entries[:50]
            if isinstance(e, dict) and isinstance(e.get("at"), str) and isinstance(e.get("title"), str)
        ]
        if self._agenda is None:
            return "Das hat gerade nicht geklappt — bitte nochmal versuchen."
        try:
            return self._agenda(day, clean)
        except Exception as exc:  # noqa: BLE001 — type only
            logger.warning(f"Tagesplan nicht gebaut ({type(exc).__name__})")
            return "Das hat gerade nicht geklappt — bitte nochmal versuchen."

    def _queue_reply(self, answer: str) -> None:
        with self._db.transaction() as conn:
            conn.execute("INSERT INTO telegram_replies (text) VALUES (?)", (answer[:MAX_TEXT],))

    async def _flush_replies(self) -> bool:
        """Answers for the PC's own bot (a core without its bot handed messages back): kept until sent."""
        for row in self._db.query("SELECT id, text FROM telegram_replies ORDER BY id"):
            try:
                sent = await self._route.send(None, row["text"])
            except Exception as exc:  # noqa: BLE001 — kept, the next round tries again
                logger.warning(f"Telegram-Antwort wartet ({type(exc).__name__})")
                sent = False
            if not sent:
                return False
            with self._db.transaction() as conn:
                conn.execute("DELETE FROM telegram_replies WHERE id = ?", (row["id"],))
        return True

    async def drain(self) -> int:
        await self._flush_replies()
        handled = 0
        for row in self._pending():
            try:
                payload = json.loads(row["payload"]) or {}
            except ValueError:
                payload = {}
            command_id = str(payload.get("id") or row["envelope_id"])
            args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            tool = payload.get("tool")
            if tool == "telegram.notice":  # a fixed notice from the core: kept until it really went out
                text = args.get("text")
                if (
                    isinstance(text, str)
                    and text.strip()
                    and not await self._route.send(None, text[:MAX_TEXT])
                ):
                    return handled  # no way out yet: the next round tries again, order kept
                await asyncio.to_thread(self._claim, row["envelope_id"], "")
                await asyncio.to_thread(self._finished, row["envelope_id"])
                handled += 1
                continue
            if tool == "telegram.agenda":
                if not await asyncio.to_thread(self._claim, row["envelope_id"], str(args.get("text") or "")):
                    continue
                answer = await asyncio.to_thread(self._joined_agenda, args)
            elif tool == "telegram.text":
                text = args.get("text")
                if not isinstance(text, str) or not text.strip():
                    self._claim(row["envelope_id"], "")
                    self._finished(row["envelope_id"])
                    continue
                if not await asyncio.to_thread(self._claim, row["envelope_id"], text):
                    continue
                # 19.16: what the server already researched for this sentence — web data, tainted on the PC
                research = args.get("research")
                try:
                    if isinstance(research, str) and research.strip():
                        answer = await self._answer(text.strip(), research=research)
                    else:
                        answer = await self._answer(text.strip())
                except Exception as exc:  # noqa: BLE001 — type only: the text could hold content (Codex)
                    logger.warning(f"Telegram-Nachricht nicht verarbeitet ({type(exc).__name__})")
                    answer = "Das hat gerade nicht geklappt — bitte nochmal versuchen."
            else:
                ref, decision = args.get("ref"), args.get("decision")
                if not await asyncio.to_thread(self._claim, row["envelope_id"], "\0press"):
                    continue
                if not (isinstance(ref, str) and _REF.fullmatch(ref) and decision in ("approved", "denied")):
                    answer = "Diese Freigabe kenne ich nicht (mehr)."
                else:
                    answer = await self._decide(ref, decision)
            if self._route.on_core:
                await asyncio.to_thread(self._result, command_id, answer)  # the core's bot sends it
            elif answer:  # a core without its bot: the PC's own bot answers — kept until it went out
                await asyncio.to_thread(self._queue_reply, answer)
            await asyncio.to_thread(self._finished, row["envelope_id"])
            await self._flush_replies()
            handled += 1
        return handled

    async def run(self) -> None:
        await self.recover()
        while not self._stopped.is_set():
            self._wake.clear()
            try:
                await self.drain()
            except Exception as exc:  # noqa: BLE001 — never silence Telegram; type only
                logger.warning(f"Telegram über den Server gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), 30)

    def stop(self) -> None:
        self._stopped.set()
        self._wake.set()
