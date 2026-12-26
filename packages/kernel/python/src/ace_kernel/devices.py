"""Which devices may talk to the core (PLAN §12 "Desktop↔Core-Kanal", M5a).

* **Enrollment:** Noah runs ``ace enroll`` on the core → a one-time token, valid 10 minutes, bound to the
  Tailscale identity (node) of the device that will use it. The core checks every connection's peer with
  Tailscale ``whois``, so a copied token is useless on any other machine.
* **Device tokens** rotate; the previous one stays valid for a short overlap so a reconnect in the middle of a
  rotation does not lock the desktop out.
* **Revoke** (``ace revoke-device``) is immediate: the token and the node binding stop working, open sessions
  are cut by the server (it asks ``authenticate`` again on every message batch).

Only SHA-256 hashes of tokens are stored; plaintext tokens exist exactly once, in the return value.
The Tailscale identity is passed in (``peer_node``) — this module never trusts a device's own claim about it.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import timedelta

from .clock import Clock, from_wire, system_clock, to_wire
from .db import Database

ENROLL_TTL = timedelta(minutes=10)
ROTATION_OVERLAP = timedelta(minutes=10)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS enrollments (
    token_hash TEXT PRIMARY KEY,
    device_id  TEXT NOT NULL,
    node       TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at    TEXT
);
CREATE TABLE IF NOT EXISTS devices (
    device_id     TEXT PRIMARY KEY,
    node          TEXT NOT NULL,
    token_hash    TEXT NOT NULL,
    prev_hash     TEXT,
    prev_until    TEXT,
    enrolled_at   TEXT NOT NULL,
    revoked_at    TEXT
);
"""


class EnrollmentError(ValueError):
    """Token unknown, used, expired, or presented from the wrong device."""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _same(a: str | None, b: str) -> bool:
    return a is not None and hmac.compare_digest(a, b)


@dataclass(frozen=True)
class Credentials:
    device_id: str
    token: str  # shown once — store it in the device's credential manager, never in a file in the repo


class DeviceRegistry:
    def __init__(self, db: Database, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SCHEMA)

    def issue_enrollment(self, device_id: str, node: str) -> str:
        """A one-time token for ``device_id`` that only the Tailscale node ``node`` can redeem, 10 minutes."""
        if not device_id or not node:
            raise ValueError("Gerät und Tailscale-Knoten sind nötig")
        token = secrets.token_urlsafe(32)
        with self._db.transaction() as conn:
            # one outstanding code per device: an older unused one would stay a back door (Codex review)
            conn.execute("DELETE FROM enrollments WHERE device_id=? AND used_at IS NULL", (device_id,))
            conn.execute(
                "INSERT INTO enrollments (token_hash, device_id, node, expires_at) VALUES (?,?,?,?)",
                (_hash(token), device_id, node, to_wire(self._clock() + ENROLL_TTL)),
            )
        return token

    def enroll(self, token: str, peer_node: str) -> Credentials:
        """Redeem a one-time token. ``peer_node`` comes from Tailscale ``whois`` of the connection."""
        now = self._clock()
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM enrollments WHERE token_hash=?", (_hash(token),)).fetchone()
            if row is None:
                raise EnrollmentError("Anmelde-Code unbekannt")
            if row["used_at"] is not None:
                raise EnrollmentError("Anmelde-Code schon benutzt")
            if from_wire(row["expires_at"]) <= now:
                raise EnrollmentError("Anmelde-Code abgelaufen")
            if not _same(row["node"], peer_node):
                raise EnrollmentError("Anmelde-Code gehört zu einem anderen Gerät")
            conn.execute(
                "UPDATE enrollments SET used_at=? WHERE token_hash=?", (to_wire(now), row["token_hash"])
            )
            conn.execute("DELETE FROM enrollments WHERE device_id=? AND used_at IS NULL", (row["device_id"],))
            device_token = secrets.token_urlsafe(32)
            conn.execute(
                "INSERT INTO devices (device_id, node, token_hash, enrolled_at) VALUES (?,?,?,?)"
                " ON CONFLICT(device_id) DO UPDATE SET node=excluded.node, token_hash=excluded.token_hash,"
                " prev_hash=NULL, prev_until=NULL, enrolled_at=excluded.enrolled_at, revoked_at=NULL",
                (row["device_id"], peer_node, _hash(device_token), to_wire(now)),
            )
        return Credentials(row["device_id"], device_token)

    def authenticate(self, device_id: str, token: str, peer_node: str) -> bool:
        """Valid token of a device that is not revoked, from the node it was enrolled on."""
        rows = self._db.query("SELECT * FROM devices WHERE device_id=?", (device_id,))
        if not rows:
            return False
        row = rows[0]
        if row["revoked_at"] is not None or not _same(row["node"], peer_node):
            return False
        presented = _hash(token)
        if _same(row["token_hash"], presented):
            return True
        return (
            _same(row["prev_hash"], presented)
            and row["prev_until"] is not None
            and self._clock() < from_wire(row["prev_until"])
        )

    def rotate(self, device_id: str) -> Credentials:
        """A fresh token; the current one keeps working for ``ROTATION_OVERLAP``."""
        new = secrets.token_urlsafe(32)
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM devices WHERE device_id=?", (device_id,)).fetchone()
            if row is None or row["revoked_at"] is not None:
                raise EnrollmentError("Gerät unbekannt oder widerrufen")
            conn.execute(
                "UPDATE devices SET prev_hash=token_hash, prev_until=?, token_hash=? WHERE device_id=?",
                (to_wire(self._clock() + ROTATION_OVERLAP), _hash(new), device_id),
            )
        return Credentials(device_id, new)

    def revoke(self, device_id: str) -> bool:
        """Cut the device off — including every code issued for it that was not used yet: an old code
        redeemed after the revoke would bring the device back to life (Codex review 2026-09-24)."""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM enrollments WHERE device_id=? AND used_at IS NULL", (device_id,))
            cursor = conn.execute(
                "UPDATE devices SET revoked_at=?, prev_hash=NULL, prev_until=NULL"
                " WHERE device_id=? AND revoked_at IS NULL",
                (to_wire(self._clock()), device_id),
            )
            return cursor.rowcount > 0
