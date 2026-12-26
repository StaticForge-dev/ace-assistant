"""The link to the core inside the running Ace service (PLAN §4/§13, M5) — only once the PC is enrolled.

``ace link join <core-url> <code>`` leaves ``data/link.json`` (core URL, device id) and the device token in
the Windows Credential Manager. When both exist, the voice server keeps an outgoing WebSocket to the core
(``link_client.LinkClient``: reconnect with backoff, a revoked device stops trying). The PC still opens no
port. Without an enrollment nothing starts and nothing changes.

The device token is only ever sent to a core inside the tailnet: the URL in ``link.json`` must name a
Tailscale IP (100.64.0.0/10, fd7a:115c:a1e0::/48); names are refused (a ``*.ts.net`` name can be public via
Funnel) — a hand-edited file pointing anywhere else is refused, so the token cannot leak to a foreign server.

What the core sends lands durably and idempotently in ``core_inbox`` (the link's ``dispatch`` contract);
what Ace does with it — queue jobs, budget status, credit reservations — comes with M5d.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from ace_core.tailscale import Whois
from ace_kernel.clock import Clock, system_clock, to_wire
from ace_kernel.db import Database
from ace_protocol import Envelope
from loguru import logger

from . import keys
from .link_client import LinkClient
from .link_setup import TOKEN_KEY, load_link

TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

_INBOX = """
CREATE TABLE IF NOT EXISTS core_inbox (
    envelope_id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
    received_at TEXT NOT NULL, handled_at TEXT);
"""


class LinkConfigError(ValueError):
    """``link.json`` names no usable core inside the tailnet."""


@dataclass(frozen=True)
class Endpoint:
    """The one canonical form of the core's address — ``join`` stores it, the running link uses it."""

    base: str  # http(s)://<ip>[:port] — for /enroll and link.json
    ws: str  # ws(s)://<ip>[:port]/link
    ip: str  # what `tailscale whois` is asked about


def endpoint(core_url: str) -> Endpoint:
    """``http://100.101.1.1:8770`` → its canonical endpoint; refuses anything but a plain Tailscale IP."""
    try:
        parts = urlsplit(core_url.strip())
        port = parts.port
    except ValueError as exc:
        raise LinkConfigError("Core-Adresse unlesbar") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise LinkConfigError("Core-Adresse muss mit http:// oder https:// beginnen")
    if "@" in parts.netloc or "%" in parts.netloc:  # also empty userinfo, IPv6 zone ids (Codex)
        raise LinkConfigError("Core-Adresse darf nur Host und Port enthalten")
    if parts.query or parts.fragment or parts.path not in ("", "/"):
        raise LinkConfigError("Core-Adresse darf nur Host und Port enthalten")
    host = parts.hostname.lower()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # no names, not even *.ts.net: with Tailscale Funnel such a name can be public
        raise LinkConfigError(f"„{host}“ ist keine Tailscale-IP (tailscale ip -4 auf dem Server)") from None
    if ip not in (TAILNET_V4 if ip.version == 4 else TAILNET_V6):
        raise LinkConfigError(f"{host} liegt nicht im Tailnet")
    netloc = (f"[{ip.compressed}]" if ip.version == 6 else ip.compressed) + (f":{port}" if port else "")
    secure = parts.scheme == "https"
    return Endpoint(f"{'https' if secure else 'http'}://{netloc}", f"{'wss' if secure else 'ws'}://{netloc}/link",
                    ip.compressed)  # fmt: skip


def link_url(core_url: str) -> str:
    return endpoint(core_url).ws


#: the core's signed Policy-Epoch (``ace_core.epochs``) — handed to the gate, NEVER run as a tool
EPOCH_TOOL = "core.policy_epoch"
#: the core's answer to „may the PC deliver this briefing?“ (``ace_core.duties``)
DUTY_TOOL = "duty.answer"
#: the core's „you delivered something that was mine“ (``ace_core.duties``, PLAN §13 reconciling)
CONFLICT_TOOL = "duty.conflict"


class DesktopInbox:
    """Durable landing place for the core's messages (one row per envelope id; repeats are ignored).
    A Policy-Epoch (PLAN §13) is not stored: it goes straight to the ``EpochGate`` (it keeps the highest one
    itself) — a command named ``EPOCH_TOOL`` is never anything but that statement."""

    def __init__(
        self,
        db: Database,
        clock: Clock = system_clock,
        *,
        gate: Any = None,
        telegram: Any = None,
        duties: Any = None,
    ) -> None:
        self._db = db
        self._clock = clock
        self._gate = gate
        self._duties = duties  # duties_pc.PcDuties — what the core delivered while no PC was there
        self._telegram = telegram
        db.script(_INBOX)

    def _store(self, envelope: Envelope) -> bool:
        payload = envelope.payload.model_dump(mode="json") if envelope.payload is not None else None
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO core_inbox (envelope_id, kind, payload, received_at) VALUES (?,?,?,?)",
                (envelope.id, envelope.kind, json.dumps(payload, ensure_ascii=False), to_wire(self._clock())),
            )
            return cursor.rowcount == 1

    async def dispatch(self, envelope: Envelope) -> None:
        """The link's ``dispatch``: raises on a storage error (the link closes, the core resends)."""
        payload = envelope.payload
        if envelope.kind == "command" and getattr(payload, "tool", None) == EPOCH_TOOL:
            if self._gate is None:
                logger.warning("Core-Link: Policy-Epoch ohne Tor verworfen")
            elif not await asyncio.to_thread(self._gate.accept, payload.args):  # type: ignore[union-attr]
                logger.warning("Core-Link: Policy-Epoch abgelehnt (Signatur, Alter oder Reihenfolge)")
            return  # acknowledged either way: a refused statement must not be sent again and again
        tool = getattr(payload, "tool", None) if envelope.kind == "command" else None
        if tool in (DUTY_TOOL, CONFLICT_TOOL):  # idempotent, at once: a resend only writes the same again
            args = payload.args if isinstance(payload.args, dict) else {}  # type: ignore[union-attr]
            if self._duties is not None:
                await asyncio.to_thread(self._duties.from_core, tool, args)
            return
        if isinstance(tool, str) and tool.startswith("telegram."):
            if self._telegram is None:
                logger.warning("Core-Link: Telegram-Befehl, aber hier läuft nichts dafür — verworfen")
                return
            args = payload.args if isinstance(payload.args, dict) else {}  # type: ignore[union-attr]
            if await self._telegram.immediate(str(payload.id), tool, args):  # type: ignore[union-attr]
                return  # Not-Aus, its release, „Bot läuft auf dem Server“: at once, never queued
        if await asyncio.to_thread(self._store, envelope):
            logger.info(f"Core-Link: {envelope.kind} angenommen")
            if tool is not None and tool.startswith("telegram.") and self._telegram is not None:
                self._telegram.wake()

    def pending(self, limit: int = 100) -> list[dict[str, Any]]:
        rows = self._db.query(
            "SELECT * FROM core_inbox WHERE handled_at IS NULL ORDER BY received_at LIMIT ?", (limit,)
        )
        return [dict(r) for r in rows]


def build(
    db: Database,
    *,
    link: dict[str, Any] | None = None,
    whois: Any = None,
    gate: Any = None,
    telegram: Any = None,
    duties: Any = None,
) -> LinkClient | None:
    """The running link, or None (not enrolled, no token, URL outside the tailnet — logged, never raised)."""
    config = link if link is not None else load_link()
    if not config:
        return None
    try:
        point = endpoint(str(config.get("core_url", "")))
        device = str(config["device_id"])
        node = str(config["core_node"])
        pin = pinned(str(config["core_fp"]))
        if not point.ws.startswith("wss://"):
            raise LinkConfigError("der Core spricht nur https (Zertifikat festgenagelt)")
    except (LinkConfigError, KeyError) as exc:
        logger.error(f"Core-Link aus: {exc} (data/link.json prüfen, neu mit `ace link join`)")
        return None
    if not keys.get(TOKEN_KEY):
        logger.warning("Core-Link aus: Geräte-Schlüssel fehlt im Windows-Tresor (neu mit `ace link join`)")
        return None
    who = whois or Whois()

    async def same_core() -> bool:
        """Before every connection: is this IP, right now, the core node we enrolled at? A CIDR alone proves
        nothing (Tailscale down, a CGNAT route): only our own tailnet's whois can say it (Codex review)."""
        found = await who(point.ip)
        if found != node:
            logger.warning(
                f"Core-Link: {point.ip} ist gerade nicht der angemeldete Core — kein Verbindungsversuch"
            )
            return False
        return True

    inbox = DesktopInbox(db, gate=gate, telegram=telegram, duties=duties)  # epochs open the gate (§13)
    return LinkClient(
        point.ws, device, lambda: keys.get(TOKEN_KEY), db, inbox.dispatch, capabilities=["voice", "pc"],
        verify=same_core, tls=pin,
    )  # fmt: skip


#: same shape as a protocol ``Id``: it becomes part of the URL path, so nothing that could leave it
ARTIFACT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


@dataclass(frozen=True)
class Target:
    """The enrolled core, checked just now: where, as whom, with which token, and the certificate pin."""

    base: str
    device: str
    token: str = field(repr=False)  # never in a repr, a log line or a traceback
    pin: aiohttp.Fingerprint = field(repr=False)


async def pinned_target(link: dict[str, Any] | None = None, whois: Any = None) -> Target:
    """Every HTTP call to the core goes through this (M5d): enrolled, https, the pinned certificate, a token
    in the vault, and ``whois`` says right now that the IP is the enrolled core node. Else ``LinkConfigError``
    — and nothing is sent."""
    config = link if link is not None else load_link()
    if not config:
        raise LinkConfigError("nicht beim Core angemeldet — erst `ace link join`")
    try:
        point = endpoint(str(config.get("core_url", "")))
        device, node = str(config["device_id"]), str(config["core_node"])
        pin = pinned(str(config["core_fp"]))
    except KeyError as exc:
        raise LinkConfigError(f"link.json unvollständig ({exc})") from None
    if not point.base.startswith("https://"):
        raise LinkConfigError("der Core spricht nur https (Zertifikat festgenagelt)")
    token = keys.get(TOKEN_KEY)
    if not token:
        raise LinkConfigError("Geräte-Schlüssel fehlt im Windows-Tresor (neu mit `ace link join`)")
    if await (whois or Whois())(point.ip) != node:
        raise LinkConfigError(f"{point.ip} ist gerade nicht der angemeldete Core — nichts gesendet")
    return Target(point.base, device, token, pin)


async def upload_artifact(
    path: Path,
    artifact_id: str,
    *,
    source: str,
    link: dict[str, Any] | None = None,
    whois: Any = None,
    http: aiohttp.ClientSession | None = None,
    **options: Any,
) -> dict[str, Any]:
    """A finished file → the core's artifact store (PLAN §13, M5d) — the same rules as the link: only the
    enrolled core node (``whois`` right before), only https with the pinned certificate, never a redirect.
    Returns the core's final status (``verified``); raises ``LinkConfigError`` / ``UploadError``."""
    from .artifact_upload import upload

    if not ARTIFACT_ID.fullmatch(artifact_id):
        raise LinkConfigError("Artefakt-Name ungültig (Buchstaben, Ziffern, _ . : -)")
    core = await pinned_target(link, whois)
    own = http is None
    session = http or aiohttp.ClientSession()
    try:
        return await upload(session, core.base, core.device, core.token, path, artifact_id, source=source,
                            tls=core.pin, **options)  # fmt: skip
    finally:
        if own:
            await session.close()


def pinned(fingerprint: str) -> aiohttp.Fingerprint:
    """The core certificate's SHA-256 (64 hex) as aiohttp's pin: any other certificate = no connection."""
    value = fingerprint.strip().lower()
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise LinkConfigError("Zertifikats-Fingerabdruck des Cores fehlt oder ist kaputt")
    return aiohttp.Fingerprint(bytes.fromhex(value))


def split_code(code: str) -> tuple[str, str]:
    """``ace-core enroll`` prints ``<one-time code>.<certificate fingerprint>`` — both parts, checked."""
    secret, dot, fingerprint = code.strip().rpartition(".")
    if not dot or not secret:
        raise LinkConfigError(
            "Code ohne Zertifikats-Fingerabdruck — bitte den ganzen Code von `ace-core enroll`"
        )
    pinned(fingerprint)
    return secret, fingerprint.lower()
