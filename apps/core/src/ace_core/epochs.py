"""Policy-Epochs from the core (PLAN §13 „VPS weg: autonome Mutationen pausieren, bis eine frische
Core-Autorisierung (Policy-Epoch) vorliegt“).

Every ``EVERY_S`` the core signs a small statement with its own Ed25519 key — a rising epoch number, the
SHA-256 of ITS policy.yaml, whether its kill switch is set, the time (``ace_kernel.epoch.sign_epoch``) — and
puts it into the link outbox of every enrolled device. The PC's ``EpochGate`` lets autonomous changes run only
while the newest statement is fresh, unstopped and names the same policy as the PC's own.

* The private key lives only on the core (``data_dir/epoch_signing.key``, 0600, created once); the PC gets the
  public half at enrollment (``/enroll`` → ``core_signing_key``) and can never mint a statement itself. It is
  written to a temp file, flushed, then hard-linked into place (atomic, never replaces): a parallel start or a
  crash never leaves a half key. Read back only as a regular, non-symlinked file — on Linux owned by us, 0600.
* Envelope: a ``command`` with the fixed tool ``EPOCH_TOOL`` — the PC hands its args to the gate, never runs
  it as a tool. Only the newest statement per device waits in the outbox (older unsent ones are dropped): a PC
  that was off for days does not get thousands of stale epochs. Only UNSENT rows are pruned (``session_id IS
  NULL``): one already on the wire stays until the PC acknowledges it; the gate refuses it if a newer one
  came first.
* The epoch number is a counter in the core's database (``UPDATE … RETURNING``): it only ever rises.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ace_kernel.connectors import public_key_of
from ace_kernel.db import Database
from ace_kernel.epoch import policy_hash, sign_epoch
from loguru import logger

EPOCH_TOOL = "core.policy_epoch"
EVERY_S = 120.0  # well inside the PC's 10-minute MAX_AGE, so one lost round never pauses Ace
KEY_FILE = "epoch_signing.key"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS core_epoch (id INTEGER PRIMARY KEY CHECK (id = 1), n INTEGER NOT NULL);
INSERT OR IGNORE INTO core_epoch (id, n) VALUES (1, 0);
"""


def signing_key(data_dir: Path) -> bytes:
    """The core's private Ed25519 key (32 raw bytes) — created once with 0600, never overwritten."""
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = data_dir / KEY_FILE
    if not os.path.lexists(path):
        _publish(path)
    return _read_private(path)


def _publish(path: Path) -> None:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

    raw = Ed25519PrivateKey.generate().private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(FileExistsError):  # two starts at once: the first one's key stays
            os.link(tmp, path)  # complete or absent — never a half-written key under the real name
        if os.name == "posix":
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _read_private(path: Path) -> bytes:
    if path.is_symlink():
        raise PermissionError(f"{path} ist ein Verweis — Signaturschlüssel nur als echte Datei")
    # O_NONBLOCK: a FIFO under that name must not hang the start (Codex round 3); files read normally
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as fh:
        info = os.fstat(fh.fileno())  # the file we actually opened, not the name
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError(f"{path} ist keine normale Datei")
        if os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()):
            raise PermissionError(f"{path}: Signaturschlüssel muss uns gehören und 0600 sein")
        data = fh.read(33)
    if len(data) != 32:
        raise ValueError(f"{path} ist kein Ed25519-Schlüssel")
    return data


def public_hex(private: bytes) -> str:
    return public_key_of(private).hex()


class EpochSender:
    def __init__(
        self,
        db: Database,
        outbox: Any,
        key: bytes,
        policy_path: Path,
        killswitch: Any,
        *,
        clock: Any = None,
        every_s: float = EVERY_S,
    ) -> None:
        self._db = db
        db.script(_SCHEMA)
        self._outbox = outbox
        self._key = key
        self._policy = policy_path
        self._kill = killswitch
        self._clock = clock or (lambda: datetime.now(UTC))
        self._every = every_s
        self._stop = asyncio.Event()

    def devices(self) -> list[str]:
        rows = self._db.query("SELECT device_id FROM devices WHERE revoked_at IS NULL ORDER BY device_id")
        return [r["device_id"] for r in rows]

    def tick(self) -> int:
        """Sign ONE new epoch and leave it (only it) in every enrolled device's outbox. Returns its number."""
        devices = self.devices()
        if not devices:
            return 0
        with self._db.transaction() as conn:
            number = int(
                conn.execute("UPDATE core_epoch SET n = n + 1 WHERE id = 1 RETURNING n").fetchone()[0]
            )
        now = self._clock()
        statement = sign_epoch(self._key, number, policy_hash(self._policy), self._kill.is_set(), now)
        stamp = now.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        origin = [{"source": "system", "ref": EPOCH_TOOL, "ts": stamp}]  # Command needs >= 1 provenance entry
        for device in devices:
            self._outbox.put(device, "command", {
                "id": f"epoch-{number}", "tool": EPOCH_TOOL, "args": statement, "target": "desktop",
                "job_id": None, "idempotency_key": f"epoch-{number}-{uuid.uuid4().hex[:8]}",
                "provenance": origin,
            })  # fmt: skip
            with self._db.transaction() as conn:  # the new one is stored: now drop the older UNSENT ones
                conn.execute(
                    "DELETE FROM outbox WHERE recipient = ? AND kind = 'command' AND session_id IS NULL"
                    " AND json_extract(payload, '$.tool') = ? AND json_extract(payload, '$.args.epoch') < ?",
                    (device, EPOCH_TOOL, number),
                )
        return number

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception:  # noqa: BLE001 — a failed round only means the PC pauses after MAX_AGE
                logger.exception("Policy-Epoch: Runde fehlgeschlagen")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), self._every)

    def stop(self) -> None:
        self._stop.set()
