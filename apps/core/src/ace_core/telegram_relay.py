"""Telegram on the core: the bot polls on the server.

* **PC connected:** Noah's text and his ✅/❌ presses go to the PC as link commands (``telegram.text``,
  ``telegram.decision``); the PC answers exactly as before (brain, tools, bound approvals) with a
  ``command_result`` whose ``answer`` the core sends to Noah. The core never waits for it: ``/stop`` must
  never queue behind a slow answer.
* **PC off:** the same command stays in the PC's durable outbox and runs when the PC connects again — Noah
  hears „gemerkt“ (a button press is not kept: the approval behind it expires on the PC within minutes).
* **Part 2 (``telegram_answers.py``):** reminders, timers and the agenda are ALWAYS the core's (its own
  calendar; the reminder clock sends them by Telegram and, with the PC connected, hands the PC a
  ``telegram.announce`` for voice/HUD — never a second Telegram). With the PC off, a sentence that needs
  nothing of the PC gets a short Groq answer — never in Privat-Modus (the PC reports it: ``telegram.private``;
  unknown counts as on). A plain „Not-Aus“ is the core's /stop, never kept for later.
* **Always on the core:** ``/stop`` (the core's own kill switch at once + ``telegram.stop`` for the PC),
  ``/weiter`` (core first, then ``telegram.release`` with the moment Noah pressed it — the PC never lets it
  lift a stop that was triggered there AFTER that moment), ``/status``.
* **From the PC:** its announcements and approval questions arrive as commands ``telegram.send`` /
  ``telegram.ask``; they are stored in ``core_inbox`` first (the link's contract) and sent from there — in
  order, marked done only once Telegram took them. Not paired yet / no bot → they wait; only a question
  that can never be asked (broken reference) is dropped, with a log line.
* **One poller — a handover, not a race:** two pollers can both fetch an update that is not confirmed yet
  and run it twice. So the core polls only once the PC confirmed that its own bot has stopped
  (``telegram.handover``, remembered). The current state (``telegram.active``) is told at start and on every
  connection of a PC, so a PC enrolled later learns it too.

Trust (Codex review 2026-10-19, ENTSCHEIDUNGEN): Telegram cannot sign messages, so whoever relays them speaks
for Noah there — by PLAN §4 that is the core. Approvals that Telegram may decide at all stay the non-sensitive
ones (mail/shop/trading/PC control: „in Ace-OS entscheiden“), and the PC audits each as coming via the server.

Only the bot token and the Groq key live here — never subscription credentials (ADR 0002, G2).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import aiohttp
from ace_kernel.db import Database
from ace_kernel.link import Outbox
from loguru import logger

from .telegram import FORWARDED

PREFIX = "tg-"
TO_PC = (
    "telegram.text",
    "telegram.decision",
    "telegram.stop",
    "telegram.release",
    "telegram.active",
    "telegram.notice",
    "telegram.agenda",
    "telegram.announce",
)
NOT_REACHED = (
    "Diese Nachricht kam beim Wechsel zwischen Server und PC nicht mehr dran: „{text}“ — "
    "bitte nochmal schicken, wenn sie noch gilt."
)
PRESS_LOST = (
    "Ein Freigabe-Knopfdruck kam beim Wechsel nicht mehr an — ob etwas lief, steht in Ace-OS (Audit)."
)

FROM_PC = ("telegram.send", "telegram.ask", "telegram.handover", "telegram.stop_seen", "telegram.private")
CONTROL = ("telegram.handover", "telegram.stop_seen", "telegram.private")  # first, never behind messages
PC_OFF = "Der PC ist gerade aus — gemerkt. Das läuft, sobald er wieder an ist."
NO_PC = "Es ist kein PC beim Server angemeldet."
REST_KEPT = "Den Rest („{rest}“) habe ich für den PC gemerkt — das läuft, sobald er wieder an ist."
DECISION_PC_OFF = (
    "Der PC ist gerade aus — Freigaben entscheidet nur er, und sie verfallen dort nach wenigen Minuten. "
    "Bitte später in Ace-OS."
)
STOPPED = "Not-Aus ausgelöst. Alles steht. Aufheben: /weiter"
ASK_TOO_LONG = "Eine Freigabe-Frage passte nicht in Telegram — bitte in Ace-OS entscheiden."
_NOT_AUS = re.compile(r"^(?:ace[,.!]?\s+)?not[\s-]?aus[.!]*$", re.I)
RETRY_S = (2, 5, 15, 30, 60)
_RUN = re.compile(r"[0-9A-Za-z_-]{1,64}")
_COUNT = re.compile(r"[0-9]{1,12}")  # plain ASCII digits, bounded (str.isdigit also takes „²“)
_SCHEMA = "CREATE TABLE IF NOT EXISTS telegram_relay_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);"


def mark_solo(db: Database) -> None:
    """Operator only (``ace-core telegram solo``, Codex 44.11): no PC bot exists that could hand over — the
    server's bot may poll at once. The same durable flag a real handover writes."""
    db.script(_SCHEMA)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO telegram_relay_state (key, value) VALUES ('handed_over', '1')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value"
        )


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TelegramRelay:
    def __init__(
        self,
        db: Database,
        outbox: Outbox,
        *,
        connected: Callable[[str], bool],
        killswitch: Any,
        clock: Callable[[], datetime] | None = None,
        answers: Any = None,
    ) -> None:
        self._db = db
        self._answers = answers  # telegram_answers.TelegramAnswers — reminders here, Groq with the PC off
        self._asking: set[asyncio.Future[Any]] = set()  # Groq requests under way
        self._outbox = outbox
        self._connected = connected
        self._kill = killswitch
        self._clock = clock or (lambda: datetime.now(UTC))
        self._bot: Any = None
        self._active = False  # what the PCs are told: does the core's bot exist
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._handed_over = asyncio.Event()
        db.script(_SCHEMA)
        if self.handed_over():
            self._handed_over.set()

    def attach(self, bot: Any) -> None:
        self._bot = bot

    def wake(self) -> None:
        """Something new in ``core_inbox`` — called from the link's dispatch (same event loop)."""
        self._wake.set()

    # --- the handover ---------------------------------------------------------------------------------

    def handed_over(self) -> bool:
        rows = self._db.query("SELECT value FROM telegram_relay_state WHERE key='handed_over'")
        return bool(rows) and rows[0]["value"] == "1"

    def _state(self, key: str, value: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO telegram_relay_state (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def _read(self, key: str) -> str | None:
        rows = self._db.query("SELECT value FROM telegram_relay_state WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def _set_handed_over(self) -> None:
        self._state("handed_over", "1")
        self._handed_over.set()

    async def until_handed_over(self) -> None:
        """The core's bot starts polling only after this (the PC's bot has stopped — never two pollers)."""
        if not self._handed_over.is_set():
            logger.info("Telegram: Server-Bot wartet, bis der PC das Abholen abgegeben hat")
        await self._handed_over.wait()

    # --- toward the PC -----------------------------------------------------------------------------------

    def devices(self) -> list[str]:
        rows = self._db.query("SELECT device_id FROM devices WHERE revoked_at IS NULL ORDER BY device_id")
        return [r["device_id"] for r in rows]

    def _pc(self) -> str | None:
        """The PC that answers: a connected one first, else the first enrolled (it gets it on connect)."""
        devices = self.devices()
        return next((d for d in devices if self._connected(d)), devices[0] if devices else None)

    def _put(self, device: str, tool: str, args: dict[str, Any]) -> str:
        command_id = f"{PREFIX}{uuid.uuid4().hex}"
        origin = [{"source": "noah", "ref": "telegram", "ts": _stamp(self._clock())}]
        self._outbox.put(device, "command", {
            "id": command_id, "tool": tool, "args": args, "target": "desktop", "job_id": None,
            "idempotency_key": command_id, "provenance": origin,
        })  # fmt: skip
        return command_id

    def _announce_to(self, device: str) -> None:
        with self._db.transaction() as conn:  # every older notice, sent or not: only the current state counts
            conn.execute(
                "DELETE FROM outbox WHERE recipient = ? AND kind = 'command'"
                " AND json_extract(payload, '$.tool') = 'telegram.active'",
                (device,),
            )
        notice: dict[str, Any] = {"on": self._active, "activation": self._activation()}
        if not self._active and (offset := self._bot_offset()) is not None:
            notice["offset"] = offset  # the PC polls again: it starts where the core's bot stopped reading
        self._put(device, "telegram.active", notice)

    def _activation(self) -> int:
        try:
            return int(self._read("activation") or "0")
        except ValueError:
            return 0

    def _bot_offset(self) -> int | None:
        """Where the core's bot stopped reading (its own state, also when it is not running now)."""
        try:
            rows = self._db.query("SELECT value FROM telegram_state WHERE key='offset'")
            return int(rows[0]["value"]) if rows else None
        except Exception:  # noqa: BLE001 — never polled here: no table
            return None

    def announce(self, active: bool) -> None:
        """At start: tell every enrolled PC whether the core's bot exists. Without one the PC polls again —
        so the next switch back to the core needs a FRESH handover (Codex: never two pollers)."""
        self._active = active
        # a CHANGE of who polls is a new activation: only a handover answering THIS one counts, and the
        # handover is needed again. A restart that changes nothing keeps it (Telegram works with the PC off).
        if self._read("last_active") != ("1" if active else "0"):
            self._state("activation", str(self._activation() + 1))
            self._state("handed_over", "0")
            self._handed_over.clear()
            self._state("last_active", "1" if active else "0")
        for device in self.devices():
            self._announce_to(device)

    def hand_back(self) -> int:
        """The core starts WITHOUT its bot while its own Telegram inbox still holds messages (fetched, not
        finished). Nothing of it is run here or later — at most once beats twice (Codex): /stop holds at once
        (first, never behind anything), everything else from Noah's chat becomes a notice through the PC
        („nicht mehr drangekommen — bitte nochmal schicken“, /weiter included). A crash in between can only
        repeat a notice. Returns how many rows were cleared."""
        try:
            rows = self._db.query("SELECT update_id, message, status FROM telegram_inbox ORDER BY update_id")
            owner_rows = self._db.query("SELECT value FROM telegram_state WHERE key='owner_chat_id'")
        except Exception:  # noqa: BLE001 — never polled here
            return 0
        owner = int(owner_rows[0]["value"]) if owner_rows else None
        device = self._pc()
        parsed = []
        for row in rows:
            try:
                message = json.loads(row["message"]) or {}
            except ValueError:
                message = {}
            chat = message.get("chat") or {}
            mine = owner is not None and chat.get("id") == owner and chat.get("type") == "private"
            if any(key in message for key in FORWARDED):  # someone else's words: never a stop (Codex r19)
                mine = False
            query = message.get("callback_query")
            by = (query.get("from") or {}).get("id") if isinstance(query, dict) else None
            pressed = owner is not None and by == owner
            text = message.get("text") if isinstance(message.get("text"), str) else ""
            parsed.append((row["update_id"], mine, pressed, text.strip()))

        def stops(text: str) -> bool:  # /stop, /stopp and the plain „Not-Aus“ (Codex 19.14)
            return text in ("/stop", "/stopp") or bool(_NOT_AUS.match(text))

        if any(mine and stops(text) for _, mine, _, text in parsed):
            self.on_stop("Telegram /stop")  # safety first, before any notice
        if device is None:
            return 0  # nobody to tell: the rows stay until a PC is enrolled again (never silently dropped)
        for update_id, mine, pressed, text in parsed:
            if pressed:
                self._put(device, "telegram.notice", {"text": PRESS_LOST})
            elif mine and text and not stops(text):
                self._put(device, "telegram.notice", {"text": NOT_REACHED.format(text=text[:120])})
            with self._db.transaction() as conn:
                conn.execute("DELETE FROM telegram_inbox WHERE update_id = ?", (update_id,))
        return len(parsed)

    def on_connected(self, device: str) -> None:
        """The link's hook: a PC (also a newly enrolled one) connected — it hears the current state. Runs
        before the link sends anything: reminder announcements left from an earlier connection are dropped
        here (Noah had them by Telegram; one could otherwise speak before a newer /stop arrives, Codex)."""
        try:
            with self._db.transaction() as conn:
                conn.execute(
                    "DELETE FROM outbox WHERE recipient = ? AND kind = 'command'"
                    " AND json_extract(payload, '$.tool') = 'telegram.announce'",
                    (device,),
                )
            self._cancel_asking()  # a Groq request under way: the PC answers now instead
            self._announce_to(device)
            if not self._active:
                self.hand_back()  # leftovers kept while no PC was enrolled: now they can be reported
        except Exception:  # noqa: BLE001 — never break the link over a notice; it comes at the next connect
            logger.exception("Telegram-Stand nicht an den PC gemeldet")

    # --- the bot's callbacks -----------------------------------------------------------------------------

    async def on_text(self, text: str) -> str | None:
        self._control()  # Codex 19.09: a privacy report the PC sent meanwhile counts before anything is asked
        if _NOT_AUS.match(text.strip()):
            self.on_stop("Telegram Not-Aus")  # like /stop: at once on the core, never kept for the PC
            return STOPPED
        device = self._pc()
        online = device is not None and self._connected(device)
        if self._answers is not None:
            # in the loop, not a thread: /stop runs here too, so check + write never interleave with it
            own = self._answers.own(text, pc_known=device is not None)
            if own is not None:
                if own.agenda is not None and online:
                    self._put(device, "telegram.agenda", {**own.agenda, "text": text})  # type: ignore[arg-type]
                    return None  # the PC answers with its own entries merged in
                return own.text
            from .telegram_answers import asks_private_mode, asks_private_off

            if asks_private_mode(text):
                self._state("private_latch", "1")
                self._cancel_asking()
            elif asks_private_off(text):
                with self._db.transaction() as conn:
                    conn.execute("DELETE FROM telegram_relay_state WHERE key='private_latch'")
        if online:
            self._put(device, "telegram.text", {"text": text})  # type: ignore[arg-type]
            return None  # the PC's answer follows
        if self._answers is not None and not self.private():
            from ace_kernel.reminders import run_unless

            # Privat-Modus (or a /stop) learned WHILE Groq is being asked cancels the request; the message
            # is then kept for the PC like any other (Codex round 9)
            def allowed() -> bool:  # also: the PC came back meanwhile — then it answers (Codex round 13)
                pc = self._pc()
                back = pc is not None and self._connected(pc)
                return not (self.private() or self._kill.is_set() or back)

            asking = asyncio.ensure_future(self._answers.simple(text, allowed))
            self._asking.add(asking)  # a privacy report or a /stop cancels it directly, too
            try:
                done, answer = await run_unless(asking, lambda: not allowed())
            finally:
                self._asking.discard(asking)
            if done and answer and allowed():  # checked again after it came back
                rest = self._answers.rest_for_pc(text)
                if rest is None:
                    return answer
                # „recherchiere X und schneid mir morgen den Clip“ (PLAN §17): the research came now, the
                # whole sentence also waits for the PC — it does the rest with the research in view
                device = self._pc()
                if device is None:
                    return f"{answer}\n\n{NO_PC}"
                # 19.16: the research rides along — on the PC it is web data (tainted, PLAN §12)
                self._put(device, "telegram.text", {"text": text, "research": answer[:4000]})
                return f"{answer}\n\n{REST_KEPT.format(rest=rest)}"
        device = self._pc()  # fresh: the PC may have connected while Groq was asked
        if device is None:
            return NO_PC
        self._put(device, "telegram.text", {"text": text})
        return None if self._connected(device) else PC_OFF

    def private(self) -> bool:
        """The Privat-Modus of THE PC (the one that answers, ``_pc``) as it last reported it — per device,
        so another or a new PC never lifts it (Codex round 8); never heard of / no PC counts as ON (no
        Groq, fail-closed). A „Privat-Modus an“ typed on Telegram holds until „Privat-Modus aus“ there."""
        device = self._pc()
        if device is None or self._read("private_latch") is not None:
            return True
        return self._read(f"pc_private:{device}") != "0"

    def _note_private(self, device: str, args: dict[str, Any]) -> None:
        """A report from the PC: ``on`` and ``rev`` (``<run>:<n>`` — the PC's revision of the state it
        reports; a snapshot keeps the revision of what it read). Within one PC run only a revision ≥ the
        known one counts (a stale snapshot never opens Groq, Codex round 3); a new run replaces it (the link
        delivers in order). Anything unreadable counts as „on“."""
        state, revision = f"pc_private:{device}", f"pc_private_rev:{device}"  # the sender, authenticated
        run, _, number = str(args.get("rev") or "").partition(":")
        if not _RUN.fullmatch(run) or not _COUNT.fullmatch(number):  # ASCII only: „²“ is no revision
            self._state(state, "1")
            self._cancel_asking()  # fail-closed — and nothing under way may still leave (Codex round 11)
            return
        old_run, _, old_number = (self._read(revision) or "").partition(":")
        if run == old_run and _COUNT.fullmatch(old_number) and int(number) < int(old_number):
            return  # older than what the core already knows
        self._state(revision, f"{run}:{int(number)}")
        self._state(state, "0" if args.get("on") is False else "1")
        if self.private():
            self._cancel_asking()

    def _cancel_asking(self) -> None:
        for asking in list(self._asking):
            asking.cancel()

    async def announce_reminder(self, text: str) -> None:
        """The reminder clock's second channel: the connected PC says it (voice/HUD, no Telegram — the core
        already sent that). Raises when no PC is connected (the channel did not reach Noah)."""
        device = self._pc()
        if device is None or not self._connected(device):
            raise ConnectionError("kein PC verbunden")
        self._put(device, "telegram.announce", {"text": text, "at": _stamp(self._clock())})

    def on_stop(self, reason: str) -> str:
        """Returns Noah's answer: only what this stop proves (Codex 44.14) — the server's stop is set, the
        PC's is handed to the outbox; the PC itself has not confirmed anything yet."""
        self._kill.trigger(reason)  # the core's own stop first: its next epoch already says „Not-Aus“
        self._cancel_asking()
        try:  # an announcement still waiting for delivery must never come before this stop (Codex round 7)
            with self._db.transaction() as conn:
                conn.execute(
                    "DELETE FROM outbox WHERE kind = 'command'"
                    " AND json_extract(payload, '$.tool') = 'telegram.announce'"
                )
        except Exception:  # noqa: BLE001 — the stop itself holds; the PC re-checks before speaking
            logger.exception("Wartende Ansagen nicht verworfen")
        devices, lost = self.devices(), False
        for device in devices:
            try:
                self._put(device, "telegram.stop", {})
            except Exception:  # noqa: BLE001 — the core's stop holds; the epoch carries it to the PC too
                lost = True
                logger.exception("Not-Aus nicht an den PC weitergegeben (Epoch meldet ihn trotzdem)")
        head = "Not-Aus auf dem Server gesetzt."
        if not devices:
            return f"{head} Kein PC angemeldet. Aufheben: /weiter"
        if lost:
            return (
                f"{head} Den Stopp-Auftrag an den PC konnte ich nicht ablegen — er sieht den Not-Aus beim "
                "nächsten Abgleich. Aufheben: /weiter"
            )
        if any(self._connected(d) for d in devices):
            return (
                f"{head} Der Stopp-Auftrag für den PC liegt bereit; seine Bestätigung steht noch aus. "
                "Aufheben: /weiter"
            )
        return f"{head} Der PC ist nicht verbunden — er stoppt, sobald er sich verbindet. Aufheben: /weiter"

    def on_release(self) -> str:
        self._kill.clear("noah")
        devices = self.devices()
        seen = self._read("stop_seen") or ""  # the newest local PC stop the core knows: newer ones hold
        for device in devices:
            self._put(device, "telegram.release", {"seen": seen})
        if not devices:
            return "Not-Aus auf dem Server aufgehoben."
        if any(self._connected(d) for d in devices):
            return "Not-Aus auf dem Server aufgehoben — der PC meldet sich gleich selbst."
        return "Not-Aus auf dem Server aufgehoben. Der PC hebt ihn auf, sobald er wieder verbunden ist."

    def status(self) -> str:
        devices = self.devices()
        if any(self._connected(d) for d in devices):
            pc = "verbunden"
        else:
            pc = "aus" if devices else "nicht angemeldet"
        stop = "AN (aufheben: /weiter)" if self._kill.is_set() else "aus"
        if self._kill.is_set():
            questions = "nur gemerkt (Not-Aus)"
        elif self._answers is None or not self._answers.can_answer:
            questions = "nur gemerkt (kein Groq-Schlüssel)"
        elif self.private():
            questions = "nur gemerkt (Privat-Modus)"
        else:
            questions = "einfache + Recherche über Groq"
        return f"Server läuft. PC: {pc}. Not-Aus: {stop}. Fragen bei PC aus: {questions}."

    async def on_decision(self, ref: str, decision: str) -> str:
        device = self._pc()
        if device is None or not self._connected(device):
            return DECISION_PC_OFF
        self._put(device, "telegram.decision", {"ref": ref, "decision": decision})
        return ""  # the PC decides the bound approval and answers itself

    # --- from the PC ---------------------------------------------------------------------------------

    def _pending(self) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT device, envelope_id, kind, payload FROM core_inbox WHERE handled_at IS NULL"
            " AND ((kind = 'command'"
            " AND json_extract(payload, '$.tool') IN ('telegram.send', 'telegram.ask'))"
            " OR (kind = 'command_result' AND json_extract(payload, '$.command_id') LIKE ?))"
            " ORDER BY rowid LIMIT 50",
            (f"{PREFIX}%",),
        )
        return [dict(r) for r in rows]

    def _done(self, device: str, envelope_id: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(  # the id stays (no redelivery), the text does not stay on the server
                "UPDATE core_inbox SET handled_at = ?, payload = '{}' WHERE device = ? AND envelope_id = ?",
                (_stamp(self._clock()), device, envelope_id),
            )

    async def deliver(self, http: aiohttp.ClientSession | None) -> int:
        """Everything the PC handed over, in order. No bot, not paired or a Telegram failure stops the round
        (nothing is lost, order is kept, the next round tries again)."""
        from .telegram import TelegramError

        self._control()
        sent = 0
        for row in self._pending():
            try:
                payload = json.loads(row["payload"]) or {}
            except ValueError:
                payload = {}
            tool = payload.get("tool") if row["kind"] == "command" else None
            if tool in CONTROL:
                continue  # done by _control
            if self._kill.is_set() and row["kind"] != "command_result":
                logger.info("Telegram: Meldung vom PC während des Not-Aus nicht gesendet")
                self._done(row["device"], row["envelope_id"])
                continue
            bot = self._bot
            if bot is None or bot.owner is None:
                logger.warning(
                    "Telegram: Nachrichten vom PC warten (kein Bot auf dem Server oder nicht gekoppelt)"
                )
                return sent
            try:
                if row["kind"] == "command_result":
                    result = payload.get("result")
                    answer = result.get("answer") if isinstance(result, dict) else None
                    if payload.get("status") not in ("ok", None) and not answer:
                        answer = "Der PC konnte das gerade nicht erledigen."
                    if isinstance(answer, str) and answer.strip() and not await bot.send(http, answer):
                        return sent  # unpaired in between: it waits
                else:
                    args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
                    text = args.get("text")
                    if not isinstance(text, str) or not text.strip():
                        pass  # nothing to say
                    elif tool == "telegram.ask":
                        ref = args.get("ref")
                        if not (isinstance(ref, str) and await bot.ask(http, text, ref)):
                            if bot.owner is None:
                                return sent
                            logger.warning("Telegram-Frage vom PC verworfen: Verweis ungültig oder zu lang")
                            if not await bot.send(http, ASK_TOO_LONG):
                                return sent
                    elif not await bot.send(http, text):
                        return sent
            except TelegramError as exc:  # our own text: no token
                logger.warning(f"{exc} — Nachricht vom PC wartet")
                return sent
            self._done(row["device"], row["envelope_id"])
            sent += 1
        return sent

    def _control(self) -> None:
        """The PC's control notices — ALL of them, before and independent of any waiting message."""
        rows = self._db.query(
            "SELECT device, envelope_id, payload FROM core_inbox"
            " WHERE handled_at IS NULL AND kind = 'command'"
            " AND json_extract(payload, '$.tool') IN (?, ?, ?) ORDER BY rowid",
            CONTROL,
        )
        for row in rows:
            try:
                payload = json.loads(row["payload"]) or {}
            except ValueError:
                payload = {}
            args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            if payload.get("tool") == "telegram.stop_seen":
                if isinstance(args.get("seen"), str) and len(args["seen"]) <= 64:
                    self._note_stop_seen(args["seen"])
            elif payload.get("tool") == "telegram.private":
                self._note_private(row["device"], args)
            elif not self._active or args.get("activation") != self._activation():
                logger.info(
                    "Telegram: alte Übergabe-Meldung des PCs verworfen (gehört zu einem früheren Start)"
                )
            else:  # the PC's bot has stopped: start where it stopped reading, then poll
                offset = args.get("offset")
                if isinstance(offset, int) and offset > 0 and self._bot is not None:
                    self._bot.adopt_offset(offset)
                self._set_handed_over()
                logger.info("Telegram: der PC hat das Abholen abgegeben — der Server-Bot übernimmt")
            self._done(row["device"], row["envelope_id"])

    def _note_stop_seen(self, seen: str) -> None:
        """Within one PC run the count only grows — an older report never overwrites a newer one (two
        reports may be queued out of order, Codex); a new run id (PC restarted) replaces it."""
        run, _, number = seen.partition(":")
        if not _RUN.fullmatch(run) or not _COUNT.fullmatch(number):
            return  # a malformed report never replaces a valid one
        old_run, _, old_number = (self._read("stop_seen") or "").partition(":")
        if run == old_run and _COUNT.fullmatch(old_number) and int(number) <= int(old_number):
            return
        self._state("stop_seen", seen)

    async def run(self) -> None:
        failures = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as http:
            while not self._stop.is_set():
                self._wake.clear()
                try:
                    await self.deliver(http)
                    failures = 0 if not self._pending() else failures + 1
                except Exception as exc:  # noqa: BLE001 — never silence the relay; type only (Codex)
                    logger.warning(f"Telegram-Weitergabe gestört ({type(exc).__name__})")
                    failures += 1
                wait = RETRY_S[min(failures, len(RETRY_S)) - 1] if failures else 30.0
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), wait)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
