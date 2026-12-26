"""The core's end of the Desktop ↔ Core link (PLAN §12/§13, M5a): one WebSocket per device connection.

Per connection:
1. The peer's Tailscale identity comes from ``whois`` of the TCP peer address — never from the device
   itself. Unknown peer → refused before the WebSocket even opens.
2. The first envelope must be a ``handshake`` from that device with a token ``DeviceRegistry`` accepts for
   that node. Its ``session_id`` numbers both directions of this connection; ``resume`` tells which of the
   core's messages of the previous session already arrived.
3. Sender and session are checked BEFORE the ledger; every inbound envelope then passes the ledger
   (duplicates and gaps never reach a handler) and is acknowledged cumulatively. The token is checked again
   for every envelope, so a revoke cuts a live session.
4. The core's outbox for that device is sent with sequence numbers of this session; the device's acks
   clear it.

``dispatch`` must be a durable, idempotent enqueue (e.g. into the core queue): the ledger has advanced
before it runs, so a message it drops is not redelivered.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from typing import Any

from ace_kernel.devices import DeviceRegistry, EnrollmentError
from ace_kernel.link import Outbox, close_when_failed, make_envelope
from ace_kernel.sync import SessionLedger
from ace_protocol import PROTOCOL_VERSION, Envelope, dump_json, parse_envelope
from aiohttp import WSCloseCode, WSMsgType, web
from loguru import logger

CORE = "core"
HANDSHAKE_TIMEOUT_S = 10.0
#: WebSocket close codes (4000–4999 are free for applications)
CLOSE_UNAUTHORIZED = 4401
CLOSE_PROTOCOL = 4400
CLOSE_REPLACED = 4409  # the same device connected again — only its newest session may live

Whois = Callable[[str | None], Awaitable[str | None]]
Dispatch = Callable[[str, Envelope], Awaitable[None]]


class _Sender:
    """The core's side of one session: one sequence counter shared by acks and outbox messages."""

    def __init__(self, ws: web.WebSocketResponse, device: str, session: str) -> None:
        self.ws, self.device, self.session = ws, device, session
        self.next_seq = 0
        self.lock = asyncio.Lock()

    async def ack(self, payload: dict[str, Any], correlation_id: str | None) -> None:
        async with self.lock:
            envelope = make_envelope(
                kind="ack",
                payload=payload,
                sender=CORE,
                recipient=self.device,
                session_id=self.session,
                seq=self.next_seq,
                correlation_id=correlation_id,
                ack_required=False,
            )
            self.next_seq += 1
            await self.ws.send_str(dump_json(envelope))

    async def flush(self, outbox: Outbox) -> int:
        async with self.lock:
            batch = outbox.next_batch(self.device, self.session, self.next_seq)
            for envelope in batch:
                await self.ws.send_str(dump_json(envelope))
            self.next_seq += len(batch)
            return len(batch)


class LinkServer:
    def __init__(
        self,
        registry: DeviceRegistry,
        ledger: SessionLedger,
        outbox: Outbox,
        whois: Whois,
        dispatch: Dispatch,
        *,
        poll_s: float = 1.0,
        signing_public: str = "",
    ) -> None:
        self._registry = registry
        #: the public half of the core's epoch key (``epochs.py``): the PC learns it once, at enrollment
        self._signing_public = signing_public
        self._ledger = ledger
        self._outbox = outbox
        self._whois = whois
        self._dispatch = dispatch
        self._poll_s = poll_s
        #: called once a device's session is up (Telegram tells the PC the current poller, M5d)
        self.on_connect: Callable[[str], None] = lambda device: None
        #: called when a device's session ends (the core remembers it was there until then, M5d)
        self.on_disconnect: Callable[[str], None] = lambda device: None
        self._live: dict[str, web.WebSocketResponse] = {}

    def connected(self, device: str) -> bool:
        """Is a session of ``device`` open right now (Telegram: the PC answers itself)?"""
        ws = self._live.get(device)
        return ws is not None and not ws.closed

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/link", self.handle)
        app.router.add_post("/enroll", self.enroll)
        return app

    async def enroll(self, request: web.Request) -> web.Response:
        """Redeem a one-time code (``ace link join`` on the PC). Bound to the caller's Tailscale node, so the
        code is useless anywhere else; the device token is returned exactly once."""
        node = await self._whois(request.remote)
        if node is None:
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        try:
            body = await request.json()
            code = body["code"]
            if not isinstance(code, str) or len(code) > 256:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return web.json_response({"error": "Anmelde-Code fehlt"}, status=400)
        try:
            creds = self._registry.enroll(code, node)
        except EnrollmentError as exc:
            logger.warning(f"Link: Anmeldung von {node} abgelehnt: {exc}")
            return web.json_response({"error": str(exc)}, status=403)
        logger.info(f"Link: Gerät {creds.device_id} angemeldet ({node})")
        answer = {"device_id": creds.device_id, "token": creds.token}
        if self._signing_public:
            answer["core_signing_key"] = self._signing_public
        return web.json_response(answer)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        node = await self._whois(request.remote)
        if node is None:
            logger.warning(f"Link: unbekannter Tailscale-Peer {request.remote} abgewiesen")
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1_000_000)
        await ws.prepare(request)
        try:
            first = await asyncio.wait_for(ws.receive(), HANDSHAKE_TIMEOUT_S)
        except TimeoutError:
            await ws.close(code=CLOSE_PROTOCOL, message=b"kein Handshake")
            return ws
        if first.type != WSMsgType.TEXT:
            await ws.close(code=CLOSE_PROTOCOL, message=b"kein Handshake")
            return ws
        try:
            hello = parse_envelope(first.data)
        except ValueError:
            await ws.close(code=CLOSE_PROTOCOL, message=b"ungueltiger Handshake")
            return ws
        payload = hello.payload
        if (
            hello.kind != "handshake"
            or hello.recipient_device != CORE
            or hello.sender_device != payload.device_id  # type: ignore[union-attr]
            or hello.session_id != payload.session_id  # type: ignore[union-attr]
        ):
            await ws.close(code=CLOSE_PROTOCOL, message=b"ungueltiger Handshake")
            return ws
        device, token = payload.device_id, payload.device_token  # type: ignore[union-attr]
        if not self._registry.authenticate(device, token, node):
            logger.warning(f"Link: Gerät {device} von {node} nicht angemeldet")
            await ws.close(code=CLOSE_UNAUTHORIZED, message=b"nicht angemeldet")
            return ws

        major = PROTOCOL_VERSION.split(".")[0]
        if {hello.v.split(".")[0], payload.protocol_version.split(".")[0]} != {major}:  # type: ignore[union-attr]
            await ws.close(code=CLOSE_PROTOCOL, message=b"Protokollversion passt nicht")  # (Codex 33.12)
            return ws
        # a FRESH session only (seq 0 of a new session_id): a reused one would restart the core's counter at 0
        # while the device still holds its old high-water mark — new messages dropped as duplicates,
        # then acked and deleted (Codex 33.01). Checked before the live session is replaced.
        status, _ = self._ledger.accept(first.data, recipient=CORE) if hello.seq == 0 else (None, None)
        if status != SessionLedger.ACCEPTED:  # seq 0 + ACCEPTED = a session never seen (r1 R1.01)
            await ws.close(code=CLOSE_PROTOCOL, message=b"Sitzung nicht neu")
            return ws
        previous = self._live.get(device)
        self._live[device] = ws  # before the await: a newer connection meanwhile replaces THIS one (26.09)
        if previous is not None and not previous.closed:
            await previous.close(code=CLOSE_REPLACED, message=b"neue Sitzung")
        session = hello.session_id
        sender = _Sender(ws, device, session)
        await sender.ack(self._ledger.ack(device, session) or {}, hello.id)
        if payload.resume is not None:  # type: ignore[union-attr]
            resume = payload.resume  # type: ignore[union-attr]
            self._outbox.acknowledged(device, resume.session_id, resume.last_acked_seq)
        logger.info(f"Link: {device} verbunden (Sitzung {session})")
        self.on_connect(device)

        pusher = asyncio.create_task(self._push(sender, token, node))
        pusher.add_done_callback(close_when_failed(ws, "Link-Sender"))
        try:
            await self._receive(ws, sender, device, token, node)
        finally:
            if self._live.get(device) is ws:
                del self._live[device]
            try:
                self.on_disconnect(device)
            except Exception:  # noqa: BLE001 — a hook never breaks the link's cleanup
                logger.exception("Link: Trennung nicht vermerkt")
            pusher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pusher
            logger.info(f"Link: {device} getrennt (Sitzung {session})")
        return ws

    async def _push(self, sender: _Sender, token: str, node: str) -> None:
        while not sender.ws.closed:
            if not self._registry.authenticate(sender.device, token, node):
                await sender.ws.close(code=CLOSE_UNAUTHORIZED, message=b"widerrufen")
                return
            await sender.flush(self._outbox)
            await asyncio.sleep(self._poll_s)

    async def _receive(
        self, ws: web.WebSocketResponse, sender: _Sender, device: str, token: str, node: str
    ) -> None:
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            if not self._registry.authenticate(device, token, node):  # revoked while connected
                await ws.close(code=CLOSE_UNAUTHORIZED, message=b"widerrufen")
                return
            try:
                envelope = parse_envelope(message.data)
            except ValueError:
                await ws.close(code=CLOSE_PROTOCOL, message=b"ungueltige Nachricht")
                return
            # identity BEFORE the ledger: an enrolled device must never move another device's counters
            if (
                envelope.recipient_device != CORE
                or envelope.sender_device != device
                or envelope.session_id != sender.session
            ):
                await ws.close(code=CLOSE_PROTOCOL, message=b"fremde Sitzung")
                return
            status = self._ledger.check(device, sender.session, envelope.seq)
            if status == SessionLedger.GAP:
                # a gap inside one TCP stream means something is broken: reconnect, the device resends
                await ws.close(code=CLOSE_PROTOCOL, message=b"gap")
                return
            if status == SessionLedger.ACCEPTED:
                if envelope.kind == "ack":
                    ack = envelope.payload
                    self._outbox.acknowledged(device, ack.session_id, ack.acked_seq)  # type: ignore[union-attr]
                    self._ledger.commit(device, sender.session, envelope.seq)
                    continue
                try:
                    await self._dispatch(device, envelope)
                except Exception:  # noqa: BLE001 — not handled = not received: the device resends it
                    logger.exception("Nachricht vom PC nicht verarbeitet — Verbindung neu, PC schickt erneut")
                    await ws.close(code=CLOSE_PROTOCOL, message=b"retry")
                    return
                self._ledger.commit(device, sender.session, envelope.seq)
            # accepted or a duplicate the device resent: confirm everything up to the high-water mark
            ack_payload = self._ledger.ack(device, sender.session)
            if ack_payload is not None:
                await sender.ack(ack_payload, correlation_id=envelope.id)
        if not ws.closed:
            await ws.close(code=WSCloseCode.OK)
