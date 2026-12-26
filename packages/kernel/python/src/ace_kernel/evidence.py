"""Encrypted evidence (PLAN §12 „sensible Belege verschlüsselt getrennt (Aufbewahrung 90 Tage)“, audit 1.60).

The hash-chained audit log says WHAT Ace did and why it was allowed; for a tool whose data is ``sensitive``
(mail, shop, CRM, trading, revenue, clipboard, screen, connectors, dev) the arguments themselves — the reply
text, the new product text, a lead's details — are business content. They never go into the audit: the
audit keeps the tool, the decision, the argument NAMES and a reference ``{evidence, hmac}``; the values go
here, encrypted, in their own database file:

* secrets are masked first, exactly like in the audit (a key in an argument never lands here either);
* one AES-256-GCM record per call, bound to its id and both dates (AAD) — a record moved to another id,
  or whose ``created_at``/``expires_at`` was changed in the file, does not open (Codex 1.60 r3);
* the key is 32 random bytes the caller provides (on the PC: the Windows Credential Manager, never on disk);
  encryption and commitment use separate keys derived from it (HKDF);
* the audit event carries an HMAC of the record (keyed — a guessable record, e.g. a paper trade, cannot be
  confirmed by hashing guesses), so the chain covers what was stored, and a record that does not match it
  is refused;
* records count for 90 days: an expired one is never shown, and it is deleted at start, on every write,
  read and listing, and by the watchdog's ``purge_file``; the keyless purge goes by ``created_at`` + 90 days
  as well as ``expires_at`` (a moved-out ``expires_at`` keeps nothing alive), and a ``created_at`` in the
  future or a date that does not parse counts as expired; with the key, every purge also deletes each
  record that no longer opens or no longer matches its fingerprint — both dates moved together in the file
  (Codex 1.60 r5) or another key's: such a record can never be read again, so it must not linger;
  deleted pages are zeroed (``secure_delete``); the file is not part of the PC's data backup
  (``backup.py``), so no copy outlives the 90 days;
* only Noah reads them, at the PC: ``ace evidence show <id>``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .clock import Clock, from_wire, system_clock, to_wire
from .db import Database

RETENTION = timedelta(days=90)
KEY_BYTES = 32
#: the file of the PC's evidence in its data folder — ``backup.py`` leaves it out
FILE_NAME = "evidence.db"
_NONCE = 12
#: how far a record's ``created_at`` may lie ahead of the clock (the PC's clock can be corrected backwards)
MAX_SKEW = timedelta(days=1)
#: a record larger than this is refused (tool arguments are small; a huge one would be an error)
MAX_PLAIN = 1024 * 1024
_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, mac TEXT NOT NULL,
    nonce BLOB NOT NULL, sealed BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS evidence_expires ON evidence (expires_at);
"""


class EvidenceError(Exception):
    """A record could not be written, found or opened (wrong key, changed, too large)."""


def canonical(record: dict[str, Any]) -> bytes:
    """The bytes that are encrypted and committed to: sorted keys, no spaces, UTF-8; the rest becomes text."""
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()


def _derive(key: bytes, purpose: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=KEY_BYTES, salt=None, info=b"ace evidence v1 " + purpose
    ).derive(key)


def _aad(evidence_id: str, created_at: str, expires_at: str) -> bytes:
    """What the encryption is bound to besides the content: the id and both stored dates."""
    return canonical({"id": evidence_id, "created_at": created_at, "expires_at": expires_at})


def is_expired(row: Any, now: datetime, retention: timedelta = RETENTION) -> bool:
    """A record no longer counts once ``expires_at`` OR ``created_at`` + ``retention`` has passed — neither
    date alone can keep it alive — or when ``created_at`` lies in the future or a date does not parse."""
    try:
        created, expires = from_wire(row["created_at"]), from_wire(row["expires_at"])
        if created > now + MAX_SKEW:  # before the sum: year 9999 + 90 days overflows (Codex 1.60 r4)
            return True
        return expires <= now or created + retention <= now
    except Exception:  # noqa: BLE001 — a broken date (parse, overflow, compare) never keeps a record
        return True


def _grouped(digest: str) -> str:
    """Four groups of 16 hex digits — the audit masks any run of 32+ key-like characters, and the reference
    must survive it (the chain covers it)."""
    return ":".join(digest[i : i + 16] for i in range(0, 64, 16))


def purge_expired(db: Database, now: datetime, retention: timedelta = RETENTION) -> int:
    """Delete every record past its 90 days — needs no key (Codex 1.60 r2: a store that cannot open, e.g.
    the Credential Manager is locked, must still lose its old records). Returns how many went."""
    try:
        rows = db.query("SELECT id, created_at, expires_at FROM evidence")
    except Exception:  # noqa: BLE001 — no table yet: nothing to delete
        return 0
    expired = [r["id"] for r in rows if is_expired(r, now, min(retention, RETENTION))]
    if expired:
        db.script("PRAGMA secure_delete=ON;")
        with db.transaction() as conn:
            conn.executemany("DELETE FROM evidence WHERE id = ?", [(i,) for i in expired])
    return len(expired)


def purge_file(path: Path, now: datetime | None = None) -> int:
    """``purge_expired`` on the evidence file, if it exists — what the PC's watchdog runs every round."""
    if not path.is_file():
        return 0
    return purge_expired(Database(path), now or datetime.now(UTC))


class EvidenceStore:
    def __init__(
        self,
        db: Database,
        key: bytes,
        *,
        clock: Clock = system_clock,
        retention: timedelta = RETENTION,
        redact: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        if not isinstance(key, bytes) or len(key) != KEY_BYTES:
            raise EvidenceError("Beleg-Schlüssel muss 32 Byte lang sein")
        self._db = db
        self._aead = AESGCM(_derive(key, b"encrypt"))
        self._mac_key = _derive(key, b"commit")
        self._bind_key = _derive(key, b"approval")
        self._clock = clock
        self._retention = retention
        self._redact = redact or (lambda record: record)
        db.script("PRAGMA secure_delete=ON;" + _SCHEMA)
        if "mac" not in {r["name"] for r in db.query("PRAGMA table_info(evidence)")}:
            db.script("ALTER TABLE evidence RENAME COLUMN sha256 TO mac;")
        self.purge()

    def binding(self, digest: str) -> str:
        """A keyed form of an approval's argument hash — what ``kernel.db`` keeps, so guessable arguments
        (a paper trade) cannot be confirmed from the file or a backup (Codex 1.60 r8)."""
        return hmac.new(self._bind_key, digest.encode(), hashlib.sha256).hexdigest()

    def commitment(self, plain: bytes) -> str:
        """The keyed fingerprint the audit keeps (HMAC-SHA256, grouped)."""
        return _grouped(hmac.new(self._mac_key, plain, hashlib.sha256).hexdigest())

    def put(self, record: dict[str, Any]) -> dict[str, str]:
        """Mask secrets, encrypt and store ``record``; returns the reference for the audit event."""
        plain = canonical(self._redact(record))
        if len(plain) > MAX_PLAIN:
            raise EvidenceError("Beleg zu groß")
        evidence_id = f"bel-{uuid.uuid4().hex[:24]}"  # 96 random bits, short enough for the masking
        nonce = os.urandom(_NONCE)
        now = self._clock()
        created_at, expires_at = to_wire(now), to_wire(now + self._retention)
        sealed = self._aead.encrypt(nonce, plain, _aad(evidence_id, created_at, expires_at))
        mac = self.commitment(plain)
        self.purge()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO evidence (id, created_at, expires_at, mac, nonce, sealed) VALUES (?,?,?,?,?,?)",
                (evidence_id, created_at, expires_at, mac, nonce, sealed),
            )
        return {"evidence": evidence_id, "hmac": mac}

    def get(self, evidence_id: str) -> dict[str, Any]:
        """The decrypted record — only for Noah at the PC (``ace evidence show``). Expired = gone."""
        self.purge()
        rows = [
            r for r in self._db.query("SELECT * FROM evidence WHERE id = ?", (evidence_id,)) if self._live(r)
        ]
        if not rows:
            raise EvidenceError("Beleg nicht gefunden (abgelaufen oder nie geschrieben)")
        row = rows[0]
        try:
            aad = _aad(evidence_id, row["created_at"], row["expires_at"])
            plain = self._aead.decrypt(bytes(row["nonce"]), bytes(row["sealed"]), aad)
        except InvalidTag:
            raise EvidenceError("Beleg lässt sich nicht öffnen (anderer Schlüssel oder verändert)") from None
        if not hmac.compare_digest(self.commitment(plain), row["mac"]):
            raise EvidenceError("Beleg passt nicht zu seinem Fingerabdruck")
        return json.loads(plain.decode())

    def listing(self) -> list[dict[str, Any]]:
        """Ids and dates of the records still counting — never the content."""
        self.purge()
        rows = self._db.query("SELECT id, created_at, expires_at FROM evidence ORDER BY created_at DESC")
        return [dict(r) for r in rows if self._live(r)]

    def _live(self, row: Any) -> bool:
        return not is_expired(row, self._clock(), min(self._retention, RETENTION))

    def purge(self) -> int:
        """Delete every record past its 90 days, and every one that does not open with this key (its dates
        were changed in the file, or it is another key's). Returns how many went."""
        gone = purge_expired(self._db, self._clock(), self._retention)
        broken = [r["id"] for r in self._db.query("SELECT * FROM evidence") if not self._opens(r)]
        if broken:
            with self._db.transaction() as conn:  # secure_delete is on for this connection
                conn.executemany("DELETE FROM evidence WHERE id = ?", [(i,) for i in broken])
        return gone + len(broken)

    def _opens(self, row: Any) -> bool:
        try:
            aad = _aad(row["id"], row["created_at"], row["expires_at"])
            plain = self._aead.decrypt(bytes(row["nonce"]), bytes(row["sealed"]), aad)
            # inside the try: a non-ASCII mac makes compare_digest raise (Codex 1.60 r6)
            return hmac.compare_digest(self.commitment(plain).encode(), str(row["mac"]).encode())
        except Exception:  # noqa: BLE001 — wrong tag, broken nonce, text or mac: never readable again
            return False
