"""Encrypted backups of the core's database for the PC (PLAN §12/§13, M5 „age-Backups zum PC“).

The PC asks ``GET /backups/core`` (same gate as the artifact store: its Tailscale node + device token). The
core takes a consistent copy of ``core.db`` in memory (SQLite backup API), encrypts it with age to the ONE
public key in ``/etc/ace/backup_recipient`` and answers with the ciphertext. Nothing in plaintext ever touches
the disk or the wire; the private key exists only on the PC (Windows Credential Manager), so the server can
write backups but never read one.

* The recipient file belongs to root (``setup.sh backup-key age1…``): Ace itself cannot redirect its backups.
  It is read on every request — setting it needs no restart. Missing or malformed → 404, nothing is sent.
* Not in the backup: the TLS and epoch keys (they never leave the server; a rebuilt server = new keys + the
  PC enrolls again) and the artifact files (clips, kept 14 days, the PC has the originals).
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import threading
from pathlib import Path
from typing import Any

from ace_kernel.db import Database
from ace_kernel.devices import DeviceRegistry
from aiohttp import web
from loguru import logger

from .artifact_api import Whois, device_allowed

RECIPIENT_FILE = Path("/etc/ace/backup_recipient")
#: the core's database is small (devices, outbox, artifact index); anything bigger is refused, not copied.
#: Below the PC's 64 MiB download limit, with room for age's few bytes of overhead (Codex).
MAX_DB = 48 * 1024 * 1024
#: ONE backup in flight — from the copy to the last byte sent (memory of a 4 GB server). A client that hangs
#: up frees it only when the copying thread is done; a client that stops reading, after ``SEND_TIMEOUT``.
_IN_FLIGHT = threading.Lock()
SEND_TIMEOUT = 120.0
#: an age X25519 recipient: ``age1`` + 58 bech32 characters, lowercase
RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")


class TooBig(RuntimeError):
    pass


def load_recipient(path: Path) -> str | None:
    """The age recipient — spelled right AND accepted by age itself (checksum); else None."""
    from pyrage import x25519

    try:
        text = path.read_text("utf-8").strip()
    except (OSError, ValueError):  # missing, unreadable, not UTF-8
        return None
    try:
        if not RECIPIENT.fullmatch(text):
            raise ValueError("Form")
        x25519.Recipient.from_str(text)
    except Exception:  # noqa: BLE001 — pyrage raises its own types
        logger.warning(f"Backup-Schlüssel in {path} ist kein gültiger age-Empfänger — keine Sicherung")
        return None
    return text


def sealed_copy(db: Database, recipient: str) -> bytes:
    """``core.db`` as one consistent snapshot of at most ``MAX_DB``, encrypted to ``recipient`` (age)."""
    import pyrage
    from pyrage import x25519

    try:
        plain = db.snapshot(max_bytes=MAX_DB)  # size checked inside the database lock and on the copy
    except ValueError:
        raise TooBig from None
    return pyrage.encrypt(plain, [x25519.Recipient.from_str(recipient)])


def _free_when_done(work: asyncio.Future[Any]) -> None:
    """Give the slot back — at once if the copy is finished, else when its thread is (Codex)."""

    def release(done: asyncio.Future[Any]) -> None:
        if not done.cancelled():
            done.exception()  # retrieved: no "never retrieved" warning
        _IN_FLIGHT.release()

    if work.done():
        release(work)
    else:
        work.add_done_callback(release)


def backup_routes(
    db: Database, registry: DeviceRegistry, whois: Whois, *, recipient_file: Path = RECIPIENT_FILE
) -> list[web.RouteDef]:
    async def fetch(request: web.Request) -> web.StreamResponse:
        if not await device_allowed(request, registry, whois):
            return web.json_response({"error": "nicht erlaubt"}, status=403)
        recipient = load_recipient(recipient_file)
        if recipient is None:
            return web.json_response({"error": "Backup-Schlüssel nicht eingerichtet"}, status=404)
        if not _IN_FLIGHT.acquire(blocking=False):
            return web.json_response({"error": "Sicherung läuft schon"}, status=429)
        work = asyncio.ensure_future(asyncio.to_thread(sealed_copy, db, recipient))
        try:
            try:
                sealed: bytes = await asyncio.shield(work)  # a hang-up does not stop the thread
            except TooBig:
                return web.json_response({"error": "Datenbank zu groß für eine Sicherung"}, status=507)
            response = web.StreamResponse(headers={
                "Content-Type": "application/octet-stream", "Cache-Control": "no-store",
                "X-Ace-Sha256": hashlib.sha256(sealed).hexdigest(),
            })  # fmt: skip
            response.content_length = len(sealed)
            await response.prepare(request)
            await asyncio.wait_for(response.write(sealed), SEND_TIMEOUT)  # the slot is held while sending
            await response.write_eof()
            logger.info(
                f"Backup: verschlüsselte Kopie ({len(sealed)} Bytes) an {request.headers['X-Ace-Device']}"
            )
            return response
        finally:
            _free_when_done(work)

    return [web.get("/backups/core", fetch)]
