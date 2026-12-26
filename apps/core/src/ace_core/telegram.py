"""Telegram remote control (PLAN §1/§12, M5b): only Noah's chat, paired once with a code.

* **Pairing:** ``ace telegram pair`` shows a 6-digit code (10 minutes, 5 tries). Noah sends
  ``/pair <code>`` to the bot from his phone → that chat id becomes the owner. Afterwards only the owner is
  heard; every other chat is ignored and reported to ``audit`` (chat id only, never the text).
* **Commands:** ``/stop`` → kill switch · ``/weiter`` → Noah lifts it (``on_release``, live test 2026-10-14)
  · ``/status`` → short state · anything else → ``on_text``.
* **Approval buttons** (PLAN §12 channel "Telegram"): ``ask`` sends a question with ✅/❌ buttons whose data
  is only a random one-use reference; a press counts only from Noah's own private chat, removes the buttons
  at once and goes to ``on_decision`` — the bound approval (nonce, expiry, single use) stays on the PC.
* **At most once:** the update offset is stored BEFORE a message is handled, so a crash in the middle never
  runs a command twice (a lost ``/status`` is harmless; a doubled action is not).
* **The token is part of Telegram's URL:** network errors are logged by type only, never with the URL.

Polling (``getUpdates``) is outbound only — on the VPS since M5d (``telegram_relay.py``); on the PC only until
the core announces that its own bot runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import aiohttp
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from loguru import logger

API = "https://api.telegram.org"
PAIR_TTL = timedelta(minutes=10)
PAIR_TRIES = 5
POLL_TIMEOUT_S = 25
STOP_WATCH_S = 5  # long poll while an answer runs (Codex 44.02)
MAX_REPLY = 4000  # Telegram allows 4096 characters
#: a message Telegram marks as forwarded — someone else's words (Bot API: forward_origin, older forward_*)
FORWARDED = ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name", "forward_date")
FORWARD_REFUSED = (
    "Weitergeleitete Nachrichten führe ich nicht aus — das sind fremde Worte. "
    "Schreib mir selbst, was ich tun soll."
)
#: Codex r19 fix review: it may have half-run — check first, never „just send again“
FAILED = (
    "Diese Nachricht konnte ich nicht fertig verarbeiten: „{text}“ — sie kann schon halb gelaufen sein "
    "(Timer, PC-Auftrag): erst „Was steht an?“ bzw. Ace-OS ansehen, dann nur bei Bedarf nochmal schicken."
)


def split_text(text: str, limit: int = MAX_REPLY) -> list[str]:
    """Telegram takes at most 4096 characters: a longer text goes in parts, cut at a line or word end."""
    parts: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest or not parts:
        parts.append(rest)
    return parts


_SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS telegram_inbox (
    update_id INTEGER PRIMARY KEY,
    message   TEXT NOT NULL,
    status    TEXT NOT NULL
);
"""

UNSURE_PRESS = (
    "Ein Freigabe-Knopfdruck wurde verarbeitet, aber die Antwort kam nicht an — ob die Aktion lief, steht in "
    "Ace-OS (Audit). Bitte nicht einfach wiederholen."
)


class TelegramError(ConnectionError):
    """Raised by the bot's own API calls; its text is made here and never holds the token or content.
    ``maybe_sent``: the request may have reached Telegram (timeout, cut connection, unreadable answer) —
    a message can have gone out; only a refused connection or Telegram's own "no" is surely unsent
    (Codex 44.08)."""

    def __init__(self, text: str, *, maybe_sent: bool = False) -> None:
        super().__init__(text)
        self.maybe_sent = maybe_sent


OnText = Callable[[str], Awaitable[str | None]]
OnDecision = Callable[[str, str], Awaitable[str]]  # (one-use reference, "approved" | "denied") → answer
_REF = re.compile(r"^ap:([0-9a-f]{32}):([yn])$")


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


class TelegramBot:
    def __init__(
        self,
        token: str,
        db: Database,
        *,
        on_text: OnText,
        on_stop: Callable[[str], str | None],
        on_release: Callable[[], str] | None = None,
        status: Callable[[], str] = lambda: "Ace läuft.",
        audit: Callable[[str, dict[str, Any]], None] | None = None,
        on_decision: OnDecision | None = None,
        api: str = API,
        clock: Clock = system_clock,
    ) -> None:
        self._base = f"{api.rstrip('/')}/bot{token}"
        self._db = db
        self._on_text = on_text
        self._on_stop = on_stop
        self._on_release = on_release
        self._status = status
        self._audit = audit or (lambda kind, data: None)
        self._on_decision = on_decision
        self._clock = clock
        self._stop = asyncio.Event()
        self._fetching: asyncio.Future[Any] | None = None  # the getUpdates call in flight
        self._recovered = False
        db.script(_SCHEMA)

    # --- state ---------------------------------------------------------------------------------------

    def _get(self, key: str) -> str | None:
        rows = self._db.query("SELECT value FROM telegram_state WHERE key=?", (key,))
        return rows[0]["value"] if rows else None

    def _set(self, key: str, value: str | None) -> None:
        with self._db.transaction() as conn:
            if value is None:
                conn.execute("DELETE FROM telegram_state WHERE key=?", (key,))
            else:
                conn.execute(
                    "INSERT INTO telegram_state (key, value) VALUES (?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )

    @property
    def owner(self) -> int | None:
        value = self._get("owner_chat_id")
        return int(value) if value is not None else None

    def adopt_offset(self, offset: int) -> None:
        """Start reading where the PC's bot stopped (M5d handover): an update it fetched is never fetched
        again here. Never moves backwards."""
        current = int(self._get("offset") or "0")
        if offset > current:
            self._set("offset", str(int(offset)))

    def set_owner(self, chat_id: int) -> None:
        """Take over a chat that was already paired elsewhere (the PC's bot, M5d move) — only the operator on
        the server can call this (``ace-core telegram owner``); any pending pairing code stops working."""
        self._set("owner_chat_id", str(int(chat_id)))
        for key in ("pair_hash", "pair_until", "pair_tries"):
            self._set(key, None)

    def start_pairing(self) -> str:
        """A fresh 6-digit code; any earlier code stops working. Pairing again replaces the owner."""
        code = f"{secrets.randbelow(1_000_000):06d}"
        self._set("pair_hash", _hash(code))
        self._set("pair_until", to_wire(self._clock() + PAIR_TTL))
        self._set("pair_tries", "0")
        return code

    def _try_pair(self, code: str, chat_id: int) -> bool:
        stored, until = self._get("pair_hash"), self._get("pair_until")
        if stored is None or until is None or from_wire(until) <= self._clock():
            return False
        tries = int(self._get("pair_tries") or "0") + 1
        self._set("pair_tries", str(tries))
        if not hmac.compare_digest(stored, _hash(code.strip())):
            if tries >= PAIR_TRIES:
                self._set("pair_hash", None)  # guessing stops here: a new code is needed
            return False
        self._set("owner_chat_id", str(chat_id))
        for key in ("pair_hash", "pair_until", "pair_tries"):
            self._set(key, None)
        return True

    # --- Telegram API --------------------------------------------------------------------------------

    async def _call(self, http: aiohttp.ClientSession, method: str, **params: Any) -> Any:
        try:
            async with http.post(f"{self._base}/{method}", json=params) as response:
                body = await response.json(content_type=None)
        except aiohttp.ClientConnectorError as exc:  # never reached Telegram: surely nothing went out
            raise TelegramError(f"Telegram nicht erreichbar ({type(exc).__name__})") from None  # no URL!
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise TelegramError(
                f"Telegram nicht erreichbar ({type(exc).__name__})", maybe_sent=True
            ) from None
        if not isinstance(body, dict) or body.get("ok") is not True:
            refused = isinstance(body, dict) and body.get("ok") is False  # Telegram's own "no": not sent
            code = body.get("error_code") if isinstance(body, dict) else None
            raise TelegramError(f"Telegram lehnt {method} ab ({code})", maybe_sent=not refused)
        return body.get("result")

    async def send(self, http: aiohttp.ClientSession, text: str) -> bool:
        """Message to Noah. False when no chat is paired yet — nothing ever goes to anyone else. A long text
        goes out in parts, never cut (Codex 19.11)."""
        owner = self.owner
        if owner is None:
            return False
        for part in split_text(text):
            await self._call(http, "sendMessage", chat_id=owner, text=part)
        return True

    async def ask(self, http: aiohttp.ClientSession, text: str, ref: str) -> bool:
        """A question with ✅/❌ buttons, to Noah only. ``ref`` = 32 hex chars, a one-use reference the PC
        maps to the bound approval — the button never carries the approval's nonce."""
        owner = self.owner
        if owner is None or not re.fullmatch(r"[0-9a-f]{32}", ref) or len(text) > MAX_REPLY:
            return False  # a question with buttons is sent whole or not at all (never cut)
        buttons = [
            [
                {"text": "✅ Freigeben", "callback_data": f"ap:{ref}:y"},
                {"text": "❌ Ablehnen", "callback_data": f"ap:{ref}:n"},
            ]
        ]
        await self._call(
            http,
            "sendMessage",
            chat_id=owner,
            text=text,
            reply_markup={"inline_keyboard": buttons},
        )
        return True

    async def _reply(self, http: aiohttp.ClientSession, chat_id: int, text: str) -> None:
        for part in split_text(text):
            await self._call(http, "sendMessage", chat_id=chat_id, text=part)

    # --- incoming ------------------------------------------------------------------------------------

    async def poll_once(self, http: aiohttp.ClientSession, timeout_s: int = POLL_TIMEOUT_S) -> int:
        """Fetch → store durably → handle. The message and the new offset go into the database in ONE
        transaction, so a crash can neither lose Noah's message nor fetch it twice (Codex review 2026-09-24:
        the offset used to move before anything was stored)."""
        if not self._recovered:
            await self._report_interrupted(http)
        if self._get("unsure_press") is not None and self.owner is not None:
            try:  # only this fixed notice is ever repeated, never a decision — and it never blocks /stop
                await self.send(http, UNSURE_PRESS)
                self._set("unsure_press", None)
            except TelegramError:
                pass  # kept: the next poll tries again
        notice = self._get("failed_notice")
        if notice is not None and self.owner is not None:
            try:  # a failure notice an earlier outage held back — said once, the message itself never re-run
                await self.send(http, notice)
                self._set("failed_notice", None)
            except TelegramError:
                pass
        # Codex 19.03: what is already stored runs first — a /stop kept from an earlier round never waits for
        # Telegram to answer the next fetch
        await self._drain(http)
        offset = int(self._get("offset") or "0")
        if self._stop.is_set():
            return 0
        self._fetching = asyncio.ensure_future(
            self._call(
                http,
                "getUpdates",
                offset=offset,
                timeout=timeout_s,
                allowed_updates=["message", "callback_query"],
            )
        )
        try:
            updates = await self._fetching
        except asyncio.CancelledError:
            if self._stop.is_set() and self._fetching.cancelled():
                return 0  # handed over mid-fetch: nothing stored or confirmed — the next poller gets it
            raise
        finally:
            self._fetching = None
        if self._stop.is_set():  # handed over while the answer was on its way: discard (no await from here on
            return 0  # to the stored offset — so the handover reads either the old or the new offset, whole)
        self._store(updates)
        await self._drain(http)
        return len(updates or [])

    def _store(self, updates: Any) -> None:
        """The fetched updates and the new offset in ONE transaction (never lost, never fetched twice)."""
        with self._db.transaction() as conn:
            for update in updates or []:
                stored = update.get("message") or {}
                if isinstance(update.get("callback_query"), dict):  # a button press, kept like a message
                    stored = {"callback_query": update["callback_query"]}
                conn.execute(
                    "INSERT OR IGNORE INTO telegram_inbox (update_id, message, status) VALUES (?,?,'new')",
                    (int(update["update_id"]), json.dumps(stored)),
                )
                conn.execute(
                    "INSERT INTO telegram_state (key, value) VALUES ('offset', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(int(update["update_id"]) + 1),),
                )

    async def _drain(self, http: aiohttp.ClientSession) -> None:
        """Handle stored messages in order, each at most once: it is marked *running* before it runs and
        removed afterwards — also when it fails, so a failing command is never repeated behind Noah's back.
        Codex 19.13: a failure does not leave the rest of the batch behind; it is raised after them."""
        failure: Exception | None = None
        rows = self._db.query("SELECT * FROM telegram_inbox WHERE status='new' ORDER BY update_id")
        rows.sort(key=lambda r: (not self._is_stop(json.loads(r["message"])), r["update_id"]))
        stops = [r["update_id"] for r in rows if self._is_stop(json.loads(r["message"]))]
        last_stop = max(stops, default=-1)
        for row in rows:
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE telegram_inbox SET status='running' WHERE update_id=?", (row["update_id"],)
                )
            message = json.loads(row["message"])
            keep = False
            try:
                if self._is_stop(message):
                    self._note_stop(row["update_id"])
                newest_stop = max(last_stop, int(self._get("last_stop_id") or "-1"))  # also the watcher's
                if row["update_id"] < newest_stop and self._is_release(message):
                    self._audit("telegram.release_superseded", {})
                    with contextlib.suppress(Exception):
                        await self.send(http, "Dein „/weiter“ kam vor deinem /stop an — der Not-Aus bleibt.")
                    continue
                await self._handle(http, message)
            except asyncio.CancelledError:
                if "callback_query" in message:
                    self._set("unsure_press", "1")
                else:  # Codex 44.05: kept as *running* — the next start reports it (never silently gone)
                    keep = True
                raise
            except Exception as exc:
                failure = failure or exc
                # Codex 19.02: never repeated (it may have half-run) — but never lost in silence either
                if "callback_query" in message:
                    self._set("unsure_press", "1")
                elif self._from_owner(message):
                    # kept durably first: a Telegram outage right now must not swallow the notice (Codex r19)
                    # appended, never overwritten: an older notice an outage held back stays (Codex r2)
                    new = FAILED.format(text=str(message.get("text") or "")[:120])
                    old = self._get("failed_notice")
                    self._set("failed_notice", f"{old}\n\n{new}"[-MAX_REPLY:] if old else new)
                    with contextlib.suppress(Exception):
                        await self.send(http, self._get("failed_notice") or "")
                        self._set("failed_notice", None)
            finally:
                if not keep:
                    with self._db.transaction() as conn:
                        conn.execute("DELETE FROM telegram_inbox WHERE update_id=?", (row["update_id"],))
        if failure is not None:  # after the whole batch: the poll loop backs off as before
            raise failure

    async def _report_interrupted(self, http: aiohttp.ClientSession) -> None:
        """A message that was *running* when Ace died is neither repeated (it may have half-run) nor
        silently dropped: Noah hears which one and can send it again."""
        rows = self._db.query("SELECT * FROM telegram_inbox WHERE status='running' ORDER BY update_id")
        for row in rows:
            stored = json.loads(row["message"])
            self._audit("telegram.interrupted", {"update_id": row["update_id"]})
            notice = None
            if self._is_stop(stored):
                # Codex 44.03: a Not-Aus is repeatable — carried out now, before any network call
                self._note_stop(int(row["update_id"]))  # durable first: an older /weiter never undoes it
                self._on_stop("Telegram /stop (nach Neustart)")
                notice = "Dein /stop kam vor dem Neustart an — Not-Aus ist jetzt gesetzt. Aufheben: /weiter"
            elif self.owner is not None and "callback_query" in stored:
                # a button may have approved and run something: never "just again"
                notice = (
                    "Beim letzten Neustart wurde ein Freigabe-Knopfdruck unterbrochen — ob die Aktion lief, "
                    "steht in Ace-OS (Audit). Bitte nicht einfach wiederholen."
                )
            elif self.owner is not None and self._from_owner(stored):  # never a stranger's text (19.05)
                text = str(stored.get("text") or "")[:120]
                notice = (
                    f"Beim letzten Neustart ist diese Nachricht nicht fertig geworden: „{text}“ — "
                    "sie kann schon halb gelaufen sein (Timer, PC-Auftrag): erst „Was steht an?“ bzw. Ace-OS "
                    "ansehen, dann nur bei Bedarf nochmal schicken."
                )
            if notice is not None:
                old = self._get("failed_notice")
                self._set("failed_notice", f"{old}\n\n{notice}"[-MAX_REPLY:] if old else notice)
            with self._db.transaction() as conn:
                conn.execute("DELETE FROM telegram_inbox WHERE update_id=?", (row["update_id"],))
        self._recovered = True

    async def _handle(self, http: aiohttp.ClientSession, message: dict[str, Any]) -> None:
        if isinstance(message.get("callback_query"), dict):
            await self._press(http, message["callback_query"])
            return
        chat = message.get("chat") or {}
        chat_id, text = chat.get("id"), message.get("text")
        if not isinstance(chat_id, int) or not isinstance(text, str) or chat.get("type") != "private":
            return
        text = text.strip()
        if any(key in message for key in FORWARDED) and text.startswith("/pair"):
            self._audit("telegram.pair_failed", {"chat_id": chat_id})  # Codex 44.01: someone else's code
            return
        if text.startswith("/pair"):
            if self._try_pair(text.removeprefix("/pair"), chat_id):
                self._audit("telegram.paired", {"chat_id": chat_id})
                await self._reply(http, chat_id, "Gekoppelt. Ab jetzt höre ich nur auf diesen Chat.")
            else:
                self._audit("telegram.pair_failed", {"chat_id": chat_id})
            return  # a wrong code gets no answer: nothing to learn for a stranger
        if chat_id != self.owner:
            self._audit("telegram.stranger", {"chat_id": chat_id})
            return
        if any(key in message for key in FORWARDED):
            self._audit("telegram.forwarded", {})
            await self._reply(http, chat_id, FORWARD_REFUSED)
            return
        if text in ("/stop", "/stopp"):
            said = self._on_stop("Telegram /stop")
            # Codex 44.14: only what the stop proves — the caller says how far it got (server, PC)
            await self._reply(http, chat_id, said or "Not-Aus ausgelöst. Aufheben: /weiter")
            return
        if text in ("/weiter", "/aufheben") and self._on_release is not None:
            await self._reply(http, chat_id, self._on_release())
            return
        if text == "/status":
            await self._reply(http, chat_id, self._status())
            return
        if text == "/start":
            await self._reply(http, chat_id, "Ace hier.")
            return
        answer = await self._while_watching(http, self._on_text(text))
        if answer:
            await self._reply(http, chat_id, answer)

    def _is_stop(self, message: dict[str, Any]) -> bool:
        """Noah's own, not forwarded /stop in his private chat."""
        return (
            self._from_owner(message)
            and not any(key in message for key in FORWARDED)
            and str(message.get("text") or "").strip() in ("/stop", "/stopp")
        )

    async def _while_watching(self, http: aiohttp.ClientSession, work: Awaitable[Any]) -> Any:
        """Codex 44.02: an answer may take a model call (up to a minute) — meanwhile new updates are still
        fetched and stored, and Noah's /stop pulls the kill switch AT ONCE (handled again in order later:
        idempotent, then answered). The watcher's fetch is the bot's fetch in flight: handover cancels it."""
        task = asyncio.ensure_future(work)
        watcher = asyncio.ensure_future(self._watch_stops(http))
        try:
            return await task
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher

    async def _watch_stops(self, http: aiohttp.ClientSession) -> None:
        while not self._stop.is_set():
            offset = int(self._get("offset") or "0")
            self._fetching = asyncio.ensure_future(
                self._call(
                    http,
                    "getUpdates",
                    offset=offset,
                    timeout=STOP_WATCH_S,
                    allowed_updates=["message", "callback_query"],
                )
            )
            try:
                updates = await self._fetching
            except TelegramError:
                await asyncio.sleep(1)
                continue
            finally:
                self._fetching = None
            if self._stop.is_set():
                return  # handed over meanwhile: nothing stored, the next poller gets it
            self._store(updates)
            for update in updates or []:
                if self._is_stop(update.get("message") or {}):
                    self._note_stop(
                        int(update["update_id"])
                    )  # durable first: an older /weiter never undoes it
                    self._on_stop("Telegram /stop")

    def _note_stop(self, update_id: int) -> None:
        """The newest /stop of Noah seen so far (Codex 44 r2): a /weiter sent before it never clears it."""
        if update_id > int(self._get("last_stop_id") or "-1"):
            self._set("last_stop_id", str(update_id))

    def _is_release(self, message: dict[str, Any]) -> bool:
        return self._from_owner(message) and str(message.get("text") or "").strip() in (
            "/weiter",
            "/aufheben",
        )

    def _from_owner(self, message: dict[str, Any]) -> bool:
        """Was this stored message written in Noah's own private chat?"""
        chat = message.get("chat") or {}
        return self.owner is not None and chat.get("id") == self.owner and chat.get("type") == "private"

    async def _press(self, http: aiohttp.ClientSession, query: dict[str, Any]) -> None:
        """A button press: only from Noah himself in his private chat; the buttons go away BEFORE anything
        runs (a second press finds nothing), then the PC decides the bound approval."""
        sender = (query.get("from") or {}).get("id")
        message = query.get("message") or {}
        chat = message.get("chat") or {}
        owner = self.owner
        if owner is None or sender != owner or chat.get("id") != owner or chat.get("type") != "private":
            self._audit(
                "telegram.stranger", {"chat_id": chat.get("id") if isinstance(chat.get("id"), int) else None}
            )
            return
        with contextlib.suppress(ConnectionError):
            await self._call(http, "answerCallbackQuery", callback_query_id=str(query.get("id") or ""))
        if isinstance(message.get("message_id"), int):
            with contextlib.suppress(ConnectionError):
                await self._call(
                    http,
                    "editMessageReplyMarkup",
                    chat_id=owner,
                    message_id=message["message_id"],
                    reply_markup={"inline_keyboard": []},
                )
        match = _REF.fullmatch(str(query.get("data") or ""))
        if match is None or self._on_decision is None:
            await self._reply(http, owner, "Diese Freigabe kenne ich nicht (mehr).")
            return
        decision = "approved" if match.group(2) == "y" else "denied"
        answer = await self._on_decision(match.group(1), decision)
        if not answer:  # on the server: the PC decides and answers itself (telegram_relay)
            return
        try:
            await self._reply(http, owner, answer)
        except Exception:  # the decision stands; the fixed notice follows at the next poll (Codex)
            self._set("unsure_press", "1")
            raise

    # --- forever -------------------------------------------------------------------------------------

    async def run(self) -> None:
        delay = 1.0
        timeout = aiohttp.ClientTimeout(total=POLL_TIMEOUT_S + 10)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            while not self._stop.is_set():
                try:
                    await self.poll_once(http)
                    delay = 1.0
                    continue  # long polling already waited; the next poll starts at once
                except TelegramError as exc:  # our own text: no token, no content
                    logger.warning(f"{exc} — neuer Versuch in {delay:.0f} s")
                except Exception as exc:  # noqa: BLE001 — a failing command must not silence the bot
                    # type only: the exception's text or a traceback could carry secrets (Codex)
                    logger.warning(f"Telegram-Nachricht nicht verarbeitet ({type(exc).__name__})")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), delay)
                delay = min(delay * 2, 60.0)

    async def stop_polling(self) -> None:
        """Stop fetching NOW (M5d handover): a getUpdates in flight is cancelled — its updates are neither
        stored nor confirmed, so the next poller receives them. Messages already fetched are still handled
        (answers go out with sendMessage, which never competes with the next poller)."""
        self._stop.set()
        fetch = self._fetching
        if fetch is not None and not fetch.done():
            fetch.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await fetch

    def stop(self) -> None:
        self._stop.set()
