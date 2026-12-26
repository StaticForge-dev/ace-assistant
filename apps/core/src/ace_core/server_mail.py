"""New mail reaches Noah when the PC is off (PLAN §14 „Abruf/Versand dürfen auf den Core“, plan-audit 3.06).

Only the *notice* moves to the server. Reading, triage and answering stay on the PC (G2: the subscription
models live there), so sending from here would add nothing: every reply is born on the PC and the PC sends
it. The IMAP server keeps every mail anyway, so the PC's own cursor picks up what came while it was off.

The core keeps one UID cursor per folder and nothing else. It never fetches a mail, not even its headers
(sender and subject are ``sensitive``, Codex 2026-11-05): it selects the inbox read-only and counts new UIDs.
Telegram says one fixed sentence with that count (ENTSCHEIDUNGEN Mail 2026-10-03). A connected PC announces
mail itself, so the core then only moves its cursor. A failed send is tried again next round (at least
once). Nothing is fetched, said or moved while the Not-Aus holds. A rejected login stops the clock until the
next restart: retrying a wrong password every few minutes could get the mailbox locked by the provider.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger

from .mail import Mailbox, MailPermanent, MailStore

#: the server only reads: no SMTP host, no address (IONOS logs in with the address itself)
SERVER_MAIL_KEYS = ("MAIL_IMAP_HOST", "MAIL_USER", "MAIL_PASSWORD")
POLL_S = 300.0  # a fresh IMAP login per round: every 5 min is enough for "a mail came"
SERVER_NOTE = "(Vom Server — der PC ist aus.)"


def mail_text(count: int) -> str:
    what = "Eine neue Mail ist" if count == 1 else f"{count} neue Mails sind"
    return f"{what} eingegangen — Ace liest sie, sobald der PC an ist.\n\n{SERVER_NOTE}"


class ServerMail:
    def __init__(
        self,
        store: MailStore,
        account: str,
        folder: str,
        connect: Callable[[], Mailbox],
        send: Callable[[str], Awaitable[bool]],
        *,
        pc_here: Callable[[], bool],
        killswitch: Any,
        poll_s: float = POLL_S,
    ) -> None:
        self._store = store
        self._account = account
        self._folder = folder
        self._connect = connect
        self._send = send
        self._pc_here = pc_here
        self._kill = killswitch
        self._poll_s = poll_s
        self._stop = asyncio.Event()

    def _look(self) -> tuple[int, int, int] | None:
        """(uidvalidity, highest new UID, new mails) — None when there is nothing to move."""
        if self._kill.is_set():
            return None
        box = self._connect()
        try:
            if self._kill.is_set():
                return None
            state = box.select(self._folder, readonly=True)
            if self._kill.is_set():
                return None
            cursor = self._store.cursor(self._account, self._folder)
            if cursor is None or cursor.uidvalidity != state.uidvalidity:
                # shortcut: a rebuilt mailbox only re-baselines (no notice for that round); the PC recovers it
                self._move(state.uidvalidity, max(state.uidnext - 1, 0))
                return None
            if self._kill.is_set():
                return None
            # shortcut: newsletters count too (spotting them needs headers), the PC's triage sorts them out
            uids = [u for u in box.uids_after(cursor.last_uid) if u > cursor.last_uid]
            return (state.uidvalidity, max(uids), len(uids)) if uids else None
        finally:
            box.close()

    def _move(self, validity: int, last: int) -> bool:
        """The cursor write, checked in the worker itself: a Not-Aus while it was queued keeps the cursor."""
        if self._kill.is_set():
            return False
        self._store.set_cursor(self._account, self._folder, validity, last, None)
        return True

    async def tick(self) -> int:
        """One round. Returns how many mails Noah was told about."""
        seen = await asyncio.to_thread(self._look)
        if seen is None or self._kill.is_set():
            return 0
        validity, last, count = seen
        told = 0 if self._pc_here() else count  # a connected PC says them itself
        if told and not await self._send(mail_text(told)):
            return 0  # not paired or stopped right before: told next round
        moved = await asyncio.to_thread(self._move, validity, last)
        return told if moved else 0

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except MailPermanent:  # no exception text: a provider may echo the login back
                logger.warning("Mail-Hinweis auf dem Server aus bis zum Neustart: Anmeldung abgelehnt")
                return
            except Exception as exc:  # noqa: BLE001 — a broken round never ends the clock
                logger.warning(f"Mail-Abruf auf dem Server gestört ({type(exc).__name__})")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._poll_s)

    def stop(self) -> None:
        self._stop.set()
