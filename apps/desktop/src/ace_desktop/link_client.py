"""The desktop's end of the Desktop ↔ Core link (PLAN §4/§13, M5a). The PC opens no port: it connects out.

One connection = one session (a fresh ``session_id``). On connect the desktop sends its handshake (seq 0) with
``resume`` = the previous session and the highest core message it already accepted there, so the core can drop
what arrived. Then both directions run on this session's numbers:

* outgoing: the desktop outbox (results, events) and the desktop's acks share one counter;
* incoming: every envelope must come from the core, for this device, in this session — then the ledger decides
  (duplicates/gaps never reach ``dispatch``), then a cumulative ack goes back. ``dispatch`` must be a durable,
  idempotent enqueue (a command that already ran is answered from its stored result, PLAN §13).

``online`` tells the rest of the desktop whether the core is reachable: autonomous, core-originated mutations
pause while it is False (PLAN §13 "VPS weg").
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import aiohttp
from ace_kernel.db import Database
from ace_kernel.link import Outbox, close_when_failed, make_envelope
from ace_kernel.sync import SessionLedger
from ace_protocol import PROTOCOL_VERSION, Envelope, dump_json, parse_envelope
from loguru import logger
from yarl import URL

CORE = "core"
BACKOFF_S = (1, 2, 5, 10, 30)
HANDSHAKE_TIMEOUT_S = 10.0


def _acks_handshake(raw: str, session: str) -> bool:
    """Is this the core's ack of our handshake (seq 0 of ``session``)?"""
    try:
        envelope = parse_envelope(raw)
    except ValueError:
        return False
    ack = envelope.payload
    return envelope.kind == "ack" and ack.session_id == session and ack.acked_seq >= 0  # type: ignore[union-attr]


Dispatch = Callable[[Envelope], Awaitable[None]]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS link_state (
    peer       TEXT PRIMARY KEY,
    session_id TEXT NOT NULL
);
"""


class LinkClosed(RuntimeError):
    """The core ended the session (``code`` = WebSocket close code, e.g. 4401 = not enrolled/revoked)."""

    def __init__(self, code: int | None) -> None:
        super().__init__(f"Verbindung zum Core beendet ({code})")
        self.code = code


class LinkClient:
    def __init__(
        self,
        url: str,
        device_id: str,
        token: Callable[[], str | None],
        db: Database,
        dispatch: Dispatch,
        *,
        capabilities: list[str] | None = None,
        poll_s: float = 1.0,
        verify: Callable[[], Awaitable[bool]] | None = None,
        tls: Any = None,
    ) -> None:
        self._url = url
        #: asked before every connection (e.g. "is this IP still our core's Tailscale node?") — False = no
        #: connection this round, the token is not sent; the next round tries again
        self._verify = verify
        #: e.g. aiohttp.Fingerprint(<pinned sha256>) — the TLS certificate the core must present
        self._tls = tls
        self._device = device_id
        self._token = token
        self._db = db
        self._dispatch = dispatch
        self._capabilities = capabilities or []
        self._poll_s = poll_s
        self.outbox = Outbox(db, sender=device_id)
        self.ledger = SessionLedger(db)
        self.online = False
        #: called (in the link's loop) every time a session to the core is up — e.g. the brain snapshot
        #: (PLAN §13 „bei jeder Verbindung“). A hook that raises is logged and never ends the session.
        self.on_connect: list[Callable[[], None]] = []
        self._stop = asyncio.Event()
        db.script(_SCHEMA)

    # --- session bookkeeping -------------------------------------------------------------------------

    def _previous_session(self) -> str | None:
        rows = self._db.query("SELECT session_id FROM link_state WHERE peer=?", (CORE,))
        return rows[0]["session_id"] if rows else None

    def _remember_session(self, session: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO link_state (peer, session_id) VALUES (?,?)"
                " ON CONFLICT(peer) DO UPDATE SET session_id=excluded.session_id",
                (CORE, session),
            )

    def _resume(self) -> dict[str, Any] | None:
        previous = self._previous_session()
        if previous is None:
            return None
        ack = self.ledger.ack(CORE, previous)
        return None if ack is None else {"session_id": previous, "last_acked_seq": ack["acked_seq"]}

    # --- one session ---------------------------------------------------------------------------------

    async def session(self, http: aiohttp.ClientSession) -> None:
        """Run one connection until it closes. Raises ``LinkClosed`` with the core's close code."""
        token = self._token()
        if not token:
            raise LinkClosed(None)
        if self._verify is not None and not await self._verify():
            raise ConnectionError("Core nicht bestätigt — kein Verbindungsversuch")
        session = f"sess-{uuid4().hex}"
        resume = self._resume()
        async with http.ws_connect(
            self._url, heartbeat=20, max_msg_size=1_000_000, ssl=self._tls if self._tls is not None else True
        ) as ws:
            reply = getattr(ws, "_response", None)
            if reply is None or reply.history or reply.url != URL(self._url):
                await ws.close()
                raise ConnectionError("Core-Verbindung umgeleitet — abgebrochen, Schlüssel nicht gesendet")
            hello = make_envelope(
                kind="handshake",
                payload={
                    "device_id": self._device,
                    "device_token": token,
                    "protocol_version": PROTOCOL_VERSION,
                    "capabilities": self._capabilities,
                    "session_id": session,
                    "resume": resume,
                },
                sender=self._device,
                recipient=CORE,
                session_id=session,
                seq=0,
            )
            await ws.send_str(dump_json(hello))
            counter = {"next": 1}
            lock = asyncio.Lock()
            # online only once the core confirmed THIS handshake: a refused or stalled one never counts
            first = await asyncio.wait_for(ws.receive(), HANDSHAKE_TIMEOUT_S)
            if first.type == aiohttp.WSMsgType.CLOSE and isinstance(first.data, int):
                raise LinkClosed(first.data)  # the core's verdict (4401 = not enrolled → stop trying)
            if (
                first.type != aiohttp.WSMsgType.TEXT
                or not _acks_handshake(first.data, session)
                or not await self._receive(ws, first.data, session, counter, lock)
            ):
                await ws.close()
                raise ConnectionError("Core hat den Handshake nicht bestätigt")  # retried with backoff
            self._remember_session(session)
            self.online = True
            logger.info(f"Core verbunden (Sitzung {session})")
            for hook in list(self.on_connect):
                try:
                    hook()
                except Exception as exc:  # noqa: BLE001 — a helper's problem never costs the connection
                    logger.warning(f"Core-Link: Haken nach dem Verbinden gestört ({type(exc).__name__})")
            pusher = asyncio.create_task(self._push(ws, session, counter, lock))
            pusher.add_done_callback(close_when_failed(ws, "Core-Link-Sender"))
            try:
                async for message in ws:
                    if message.type != aiohttp.WSMsgType.TEXT:
                        continue
                    if not await self._receive(ws, message.data, session, counter, lock):
                        await ws.close()
                        break
            finally:
                self.online = False
                pusher.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await pusher
            raise LinkClosed(ws.close_code)

    async def _push(
        self, ws: aiohttp.ClientWebSocketResponse, session: str, counter: dict[str, int], lock: asyncio.Lock
    ) -> None:
        while not ws.closed:
            async with lock:
                batch = self.outbox.next_batch(CORE, session, counter["next"])
                counter["next"] += len(batch)
                for envelope in batch:
                    await ws.send_str(dump_json(envelope))
            await asyncio.sleep(self._poll_s)

    async def _receive(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        raw: str,
        session: str,
        counter: dict[str, int],
        lock: asyncio.Lock,
    ) -> bool:
        """Handle one inbound envelope; False = protocol broken, reconnect."""
        try:
            envelope = parse_envelope(raw)
        except ValueError:
            logger.warning("Core schickte eine ungültige Nachricht — neu verbinden")
            return False
        if envelope.sender_device != CORE or envelope.recipient_device != self._device:
            return False
        if envelope.session_id != session:
            return False
        status = self.ledger.check(CORE, session, envelope.seq)
        if status == SessionLedger.GAP:
            return False
        if status == SessionLedger.ACCEPTED:
            if envelope.kind == "ack":
                ack = envelope.payload
                self.outbox.acknowledged(CORE, ack.session_id, ack.acked_seq)  # type: ignore[union-attr]
                self.ledger.commit(CORE, session, envelope.seq)
                return True
            try:
                await self._dispatch(envelope)
            except Exception:  # noqa: BLE001 — not handled = not received: reconnect, the core resends
                logger.exception("Befehl vom Core nicht verarbeitet — neu verbinden, der Core schickt erneut")
                return False
            self.ledger.commit(CORE, session, envelope.seq)
        if not envelope.ack_required:
            return True
        payload = self.ledger.ack(CORE, session)
        if payload is None:
            return True
        async with lock:
            ack = make_envelope(
                kind="ack",
                payload=payload,
                sender=self._device,
                recipient=CORE,
                session_id=session,
                seq=counter["next"],
                correlation_id=envelope.id,
                ack_required=False,
            )
            counter["next"] += 1
            await ws.send_str(dump_json(ack))
        return True

    # --- forever -------------------------------------------------------------------------------------

    async def run(self) -> None:
        """Keep the link up: reconnect with backoff; a revoked/unknown device (4401) stops trying."""
        attempt = 0
        async with aiohttp.ClientSession() as http:
            while not self._stop.is_set():
                try:
                    await self.session(http)
                except LinkClosed as closed:
                    if closed.code == 4401 or closed.code is None:
                        logger.error(
                            "Core lehnt dieses Gerät ab (nicht angemeldet/widerrufen) — kein neuer Versuch"
                        )
                        return
                    attempt = 0
                except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                    logger.info(f"Core nicht erreichbar ({type(exc).__name__}) — neuer Versuch")
                except Exception:  # noqa: BLE001 — nothing a peer sends may end the reconnect loop (Codex 33.06)
                    logger.exception("Core-Link: unerwarteter Fehler — neuer Versuch")
                delay = BACKOFF_S[min(attempt, len(BACKOFF_S) - 1)]
                attempt += 1
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), delay)

    def stop(self) -> None:
        self._stop.set()
