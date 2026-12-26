"""The core's artifact store (PLAN §13, M5c): clips the PC uploads for posting while it is off.

* **Resumable:** the PC uploads in chunks; after a drop it asks ``status`` for the offset and continues
  there. A chunk at any other offset is refused — no holes, no overlaps.
* **Verified:** only a complete file whose SHA-256 matches the announced one becomes ``verified``; only a
  verified artifact may be scheduled for posting. A mismatch → ``failed``, the bytes are deleted.
* **Quota:** 20 GB in total, 2 GB per file. The full size is reserved when an upload begins, so parallel
  uploads can never overfill the disk (one ``BEGIN IMMEDIATE`` transaction). Warning from 80 %, no new
  uploads from 90 %.
* **Retention:** 14 days after the post; ``cleanup`` (daily job) deletes expired artifacts and abandoned
  uploads.

File names are the SHA-256 of the artifact id: protocol ids may contain ``:`` — on Windows ``a:b`` would
silently write an NTFS alternate data stream — so an id never becomes a path.

* **Encrypted at rest (PLAN §12, plan-audit 3.24):** with a ``key`` (the server always passes one, derived
  from core.db's ``systemd-creds`` key) every chunk is stored as one AES-256-GCM record the moment it
  arrives — no clear bytes on disk, not even while uploading. A record is bound to its artifact and its
  offset (associated data), so records cannot be swapped or reordered; ``chunks`` checks size and SHA-256
  again while reading. Clear files from before (no header) are encrypted once at start.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from ace_protocol import MODELS
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

GB = 1024**3
QUOTA_BYTES = 20 * GB
MAX_FILE_BYTES = 2 * GB
WARN_AT = 0.80
STOP_AT = 0.90
RETENTION_AFTER_POST = timedelta(days=14)
#: every artifact costs at least this on disk (filesystem blocks, inode, database row) — a million 1-byte
#: uploads must not pass a quota that only counts their bytes (Codex 36.06)
MIN_FOOTPRINT = 64 * 1024
INODE_RESERVE = 10_000  # free inodes the disk keeps (Linux; r1.04)
_STRIPES = 256  # artifact locks; two ids on one stripe only wait for each other
MAX_ARTIFACTS = (
    5_000  # all rows, failed ones too (r2.03) — the daily cleanup frees them; a clip a day is far below
)
DISK_RESERVE = 2 * GB  # the disk itself keeps this free, whatever the quota says
_NAME = re.compile(r"[0-9a-f]{64}(\.part)?")  # the store's own file names (``_file``/``_part``)
ABANDONED_AFTER = timedelta(days=2)  # an upload nobody continued for 2 days gives its reservation back

_SCHEMA = """
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id     TEXT PRIMARY KEY,
    sha256          TEXT NOT NULL,
    mime            TEXT NOT NULL,
    size            INTEGER NOT NULL,
    source          TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    retention_until TEXT,
    upload_state    TEXT NOT NULL,
    received        INTEGER NOT NULL DEFAULT 0
);
"""

#: An encrypted artifact file starts with this; then records ``[length:4][nonce:12][ciphertext+tag]``.
MAGIC = b"ACEART1\n"
_LENGTH = struct.Struct(">I")
_NONCE = 12
_TAG = 16
_RECORD_OVERHEAD = _LENGTH.size + _NONCE + _TAG  # 32 bytes per record
#: One record per this many clear bytes on average at most (the upload API sends >= 256 KiB chunks anyway).
RECORD_MIN = 4096
#: No record carries more clear bytes than this (the upload API sends <= 8 MiB) — checked before reading one.
MAX_RECORD = 16 * 1024 * 1024


def _sync_dir(folder: Path) -> None:
    """fsync a directory, so a rename in it survives a power cut (POSIX; Windows has no directory handles
    for this and journals renames itself — the server runs Linux)."""
    if os.name != "posix":
        return
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _clear_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def artifact_key(db_key: str) -> bytes:
    """The artifact key, derived from core.db's key (one secret in ``systemd-creds``, separate use)."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b"ace-core artifacts v1").derive(
        db_key.encode("utf-8")
    )


class ArtifactError(ValueError):
    """Upload refused: store full, file too big, wrong offset, unknown artifact, …"""


class StoreFull(ArtifactError):
    pass


class Stopped(ArtifactError):
    """Not-Aus or the device's revocation came while the operation waited — nothing committed (36.04)."""


class WrongOffset(ArtifactError):
    def __init__(self, expected: int) -> None:
        super().__init__(f"Block an falscher Stelle — weiter bei Byte {expected}")
        self.expected = expected


@dataclass(frozen=True)
class Usage:
    used: int  # stored + reserved bytes
    quota: int

    @property
    def ratio(self) -> float:
        return self.used / self.quota if self.quota else 1.0

    @property
    def warn(self) -> bool:
        return self.ratio >= WARN_AT

    @property
    def accepting(self) -> bool:
        return self.ratio < STOP_AT


class ArtifactStore:
    def __init__(
        self,
        db: Database,
        root: Path,
        *,
        quota: int = QUOTA_BYTES,
        max_file: int = MAX_FILE_BYTES,
        clock: Clock = system_clock,
        key: bytes | None = None,
        min_footprint: int = MIN_FOOTPRINT,
    ) -> None:
        self._db = db
        self._min = min_footprint
        self._root = root
        self._quota = quota
        self._max_file = max_file
        self._clock = clock
        self._aead = AESGCM(key) if key is not None else None
        self._locks = [threading.Lock() for _ in range(_STRIPES)]  # bounded, whatever ids arrive (r1.05)
        root.mkdir(parents=True, exist_ok=True)
        db.script(_SCHEMA)
        columns = {row["name"] for row in db.query("PRAGMA table_info(artifacts)")}
        if "stored" not in columns:  # bytes of the .part file the database has counted (encrypted records)
            db.script("ALTER TABLE artifacts ADD COLUMN stored INTEGER NOT NULL DEFAULT 0;")
        if "sealed" not in columns:  # 1 = stored as encrypted records; the format is never guessed from bytes
            db.script("ALTER TABLE artifacts ADD COLUMN sealed INTEGER NOT NULL DEFAULT 0;")
        if self._aead is not None:
            self._encrypt_old_files()

    # --- encryption ----------------------------------------------------------------------------------

    @staticmethod
    def _aad(artifact_id: str, offset: int) -> bytes:
        return hashlib.sha256(artifact_id.encode("utf-8")).digest() + offset.to_bytes(8, "big")

    def _record(self, artifact_id: str, offset: int, data: bytes) -> bytes:
        assert self._aead is not None
        nonce = os.urandom(_NONCE)
        sealed = self._aead.encrypt(nonce, data, self._aad(artifact_id, offset))
        return _LENGTH.pack(len(sealed)) + nonce + sealed

    def _plain(self, artifact_id: str, path: Path, *, sealed: bool, size: int) -> Iterator[bytes]:
        """The clear bytes of a stored file of ``size`` clear bytes, record by record. ``sealed`` comes from
        the database, never from the file. Raises ``ArtifactError`` on any tampering, a missing key or a clear
        file in an encrypted store."""
        if sealed and self._aead is None:
            raise ArtifactError("Artefakt ist verschlüsselt — Schlüssel fehlt")
        if not sealed and self._aead is not None:
            raise ArtifactError("Artefakt liegt unverschlüsselt vor")
        with open(path, "rb") as fh:
            if self._aead is None:
                yield from iter(lambda: fh.read(1 << 20), b"")
                return
            if fh.read(len(MAGIC)) != MAGIC:
                raise ArtifactError("Artefakt-Datei beschädigt")
            offset = 0
            while True:
                size_bytes = fh.read(_LENGTH.size)
                if not size_bytes:
                    return
                if len(size_bytes) != _LENGTH.size:  # cut inside a record's length (Codex 3.24)
                    raise ArtifactError("Artefakt-Datei beschädigt")
                (length,) = _LENGTH.unpack(size_bytes)
                # checked BEFORE reading: a changed length must not pull gigabytes into memory (Codex 3.24)
                if length < _TAG or length > min(MAX_RECORD, size - offset) + _TAG:
                    raise ArtifactError("Artefakt-Datei beschädigt")
                nonce, sealed_bytes = fh.read(_NONCE), fh.read(length)
                if len(nonce) != _NONCE or len(sealed_bytes) != length:
                    raise ArtifactError("Artefakt-Datei beschädigt")
                try:
                    data = self._aead.decrypt(nonce, sealed_bytes, self._aad(artifact_id, offset))
                except InvalidTag:
                    raise ArtifactError("Artefakt-Datei beschädigt oder verändert") from None
                offset += len(data)
                yield data

    def _sha_of(self, artifact_id: str, path: Path, *, sealed: bool, size: int) -> str | None:
        digest, total = hashlib.sha256(), 0
        try:
            for block in self._plain(artifact_id, path, sealed=sealed, size=size):
                digest.update(block)
                total += len(block)
        except (ArtifactError, OSError):
            return None
        return digest.hexdigest() if total == size else None

    def _encrypt_old_files(self) -> None:
        """Rows from before encryption (``sealed = 0``) — once, crash-safe, the format never guessed from
        bytes: a verified clip whose clear bytes match its SHA-256 is encrypted (temp file, fsync, replace,
        then the row says sealed); one that already decrypts to its SHA-256 (a crash after the replace) is
        just marked; anything else fails. Unfinished clear uploads are dropped — the PC uploads them again;
        failed ones only lose their files. A row says sealed only once its file change is on disk: if the
        directory cannot be synced, the store does not start (the row stays sealed = 0 — Codex 3.24 rounds
        4-6: a store that kept running could let a retry seal the row over a clear file)."""
        for row in self._db.query("SELECT * FROM artifacts WHERE sealed = 0"):
            artifact_id, size = row["artifact_id"], row["size"]
            final, part = self._file(artifact_id), self._part(artifact_id)
            if row["upload_state"] != "verified":
                for path in (part, final):  # a crash between rename and commit leaves the final name (Codex)
                    path.unlink(missing_ok=True)
                self._sync_or_stop()
                if row["upload_state"] == "failed":  # never retried as a fresh upload here
                    self._set(artifact_id, "sealed=1")
                else:
                    self._set(artifact_id, "received=0, stored=0, sealed=1, upload_state='pending'")
                continue
            if final.exists() and _clear_sha(final) == row["sha256"]:
                tmp = final.with_suffix(".enc")
                with open(final, "rb") as src, open(tmp, "wb") as dst:
                    dst.write(MAGIC)
                    offset = 0
                    for block in iter(lambda: src.read(1 << 20), b""):
                        dst.write(self._record(artifact_id, offset, block))
                        offset += len(block)
                    dst.flush()
                    os.fsync(dst.fileno())
                os.replace(tmp, final)
            if self._sha_of(artifact_id, final, sealed=True, size=size) == row["sha256"]:
                self._sync_or_stop()  # the replace on disk before the row says so (Codex 3.24 round 3)
                self._set(artifact_id, "sealed=1")
            else:
                for path in (part, final):
                    path.unlink(missing_ok=True)
                self._sync_or_stop()
                self._set(artifact_id, "upload_state='failed', sealed=1")

    def _sync_or_stop(self) -> None:
        try:
            _sync_dir(self._root)
        except OSError as exc:
            raise ArtifactError(
                f"Artefakt-Ordner nicht auf die Platte geschrieben ({exc}) — Start abgebrochen"
            ) from exc

    def _set(self, artifact_id: str, assignments: str) -> None:
        with self._db.transaction() as conn:
            conn.execute(f"UPDATE artifacts SET {assignments} WHERE artifact_id=?", (artifact_id,))

    def _footprint(self) -> str:
        """SQL for the bytes an artifact may take on disk: its size plus, encrypted, the header and the
        overhead of at most one record per ``RECORD_MIN`` bytes (+2) — the quota counts that (Codex 3.24)."""
        if self._aead is None:
            return f"(size + {self._min})"
        return f"(size + {self._min} + {len(MAGIC)} + {_RECORD_OVERHEAD} * (size / {RECORD_MIN} + 2))"

    def _records_left(self, row: Any, offset: int, data: bytes) -> bool:
        """An encrypted upload may use at most size / RECORD_MIN + 2 records: tiny chunks cannot blow up."""
        limit = row["size"] // RECORD_MIN + 2
        done = (row["stored"] - len(MAGIC) - row["received"]) // _RECORD_OVERHEAD if row["stored"] else 0
        last = offset + len(data) == row["size"]  # otherwise one more record must still be possible
        return done + 1 <= limit if last else done + 1 < limit

    # --- paths ---------------------------------------------------------------------------------------

    def _file(self, artifact_id: str) -> Path:
        return self._root / hashlib.sha256(artifact_id.encode("utf-8")).hexdigest()

    def _part(self, artifact_id: str) -> Path:
        return self._file(artifact_id).with_suffix(".part")

    # --- queries -------------------------------------------------------------------------------------

    def _row(self, artifact_id: str) -> Any:
        rows = self._db.query("SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,))
        if not rows:
            raise ArtifactError(f"Artefakt {artifact_id} unbekannt")
        return rows[0]

    def usage(self) -> Usage:
        rows = self._db.query(
            f"SELECT COALESCE(SUM({self._footprint()}), 0) AS used FROM artifacts"
            " WHERE upload_state != 'failed'"
        )
        return Usage(int(rows[0]["used"]), self._quota)

    def status(self, artifact_id: str) -> dict[str, Any]:
        """The protocol ``Artifact`` plus ``received`` — where a resumed upload continues."""
        row = self._row(artifact_id)
        artifact = {
            "artifact_id": row["artifact_id"],
            "sha256": row["sha256"],
            "mime": row["mime"],
            "size": row["size"],
            "source": row["source"],
            "created_at": row["created_at"],
            "retention_until": row["retention_until"],
            "upload_state": row["upload_state"],
        }
        MODELS["Artifact"].model_validate(artifact)
        return {**artifact, "received": row["received"]}

    def _verified(self, artifact_id: str) -> Any:
        row = self._row(artifact_id)
        if row["upload_state"] != "verified":
            raise ArtifactError(f"Artefakt {artifact_id} ist nicht geprüft")
        return row

    def chunks(self, artifact_id: str) -> Iterator[bytes]:
        """The clear bytes of a VERIFIED artifact — nothing else may be posted. Size and SHA-256 are checked
        again on the way: a file changed on disk raises ``ArtifactError`` at the end at the latest, so a
        consumer must not publish before the iteration finished."""
        row = self._verified(artifact_id)
        digest, total = hashlib.sha256(), 0
        for block in self._plain(
            artifact_id, self._file(artifact_id), sealed=bool(row["sealed"]), size=row["size"]
        ):
            digest.update(block)
            total += len(block)
            if total > row["size"]:
                raise ArtifactError("Artefakt-Datei länger als geprüft")
            yield block
        if total != row["size"] or digest.hexdigest() != row["sha256"]:
            raise ArtifactError("Artefakt-Datei passt nicht mehr zur Prüfsumme")

    # --- upload --------------------------------------------------------------------------------------

    def _lock(self, artifact_id: str) -> threading.Lock:
        """One finisher or retry per artifact at a time (Codex 36.03). shortcut: per process — the core is one
        service; a second process on the same store would need a file lock."""
        return self._locks[hashlib.sha256(artifact_id.encode("utf-8")).digest()[0] % _STRIPES]

    def begin(
        self,
        artifact_id: str,
        *,
        sha256: str,
        mime: str,
        size: int,
        source: str,
        allowed: Callable[[], bool] = lambda: True,
    ) -> dict[str, Any]:
        """Announce an upload and reserve its full size. Announcing the same file again resumes it.
        ``allowed`` (Not-Aus + device still enrolled) is asked inside the transaction, before it commits."""
        with self._lock(artifact_id):
            return self._begin(
                artifact_id, sha256=sha256, mime=mime, size=size, source=source, allowed=allowed
            )

    def _begin(
        self, artifact_id: str, *, sha256: str, mime: str, size: int, source: str, allowed: Callable[[], bool]
    ) -> dict[str, Any]:
        now = to_wire(self._clock())
        MODELS["Artifact"].model_validate(
            {
                "artifact_id": artifact_id,
                "sha256": sha256,
                "mime": mime,
                "size": size,
                "source": source,
                "created_at": now,
                "retention_until": None,
                "upload_state": "pending",
            }
        )
        if size > self._max_file:
            raise ArtifactError(f"Datei zu groß ({size / GB:.1f} GB, max. {self._max_file / GB:.0f} GB)")
        with self._db.transaction() as conn:
            existing = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
            if existing is not None:
                if existing["sha256"] != sha256 or existing["size"] != size:
                    raise ArtifactError(f"Artefakt {artifact_id} gibt es schon mit anderem Inhalt")
                if existing["upload_state"] != "failed":
                    return self.status(artifact_id)  # resume (or already verified)
                conn.execute(
                    "DELETE FROM artifacts WHERE artifact_id=?", (artifact_id,)
                )  # retry a failed one
            used = conn.execute(
                f"SELECT COALESCE(SUM({self._footprint()}), 0) AS used FROM artifacts"
                " WHERE upload_state != 'failed'"
            ).fetchone()["used"]
            needed = conn.execute(
                f"SELECT {self._footprint()} AS n FROM (SELECT ? AS size)", (size,)
            ).fetchone()
            if used + needed["n"] > self._quota * STOP_AT:
                raise StoreFull(
                    f"Speicher fast voll ({used / GB:.1f} von {self._quota / GB:.0f} GB)"
                    " — keine neuen Uploads"
                )
            rows = conn.execute("SELECT COUNT(*) AS n FROM artifacts").fetchone()  # failed too (r2.03)
            if rows["n"] >= MAX_ARTIFACTS:
                raise StoreFull(
                    f"Schon {MAX_ARTIFACTS} Artefakte (auch fehlgeschlagene, die Aufräumrunde löscht sie)"
                    " — keine neuen Uploads"
                )
            # open uploads still write what they reserved: that space is not free any more (r2.02)
            owed = conn.execute(
                f"SELECT COALESCE(SUM(MAX(0, {self._footprint()} - COALESCE(stored, 0))), 0) AS n"
                " FROM artifacts WHERE upload_state IN ('pending', 'partial')"
            ).fetchone()["n"]
            if shutil.disk_usage(self._root).free < needed["n"] + owed + DISK_RESERVE:  # other files too
                raise StoreFull("Platte des Servers fast voll — keine neuen Uploads")
            if hasattr(os, "statvfs"):  # the server; f_files 0 = a filesystem without an inode limit
                fs = os.statvfs(self._root)
                if fs.f_files and fs.f_favail < INODE_RESERVE:
                    raise StoreFull("Server hat kaum noch freie Datei-Einträge — keine neuen Uploads")
            if not allowed():
                raise Stopped("Not-Aus aktiv oder Gerät gesperrt — nichts reserviert")
            # before the new row is visible: a queued write never lands in a part removed later (26.05)
            self._part(artifact_id).unlink(missing_ok=True)
            conn.execute(
                "INSERT INTO artifacts (artifact_id, sha256, mime, size, source, created_at, updated_at,"
                " upload_state, received, sealed) VALUES (?,?,?,?,?,?,?, 'pending', 0, ?)",
                (artifact_id, sha256, mime, size, source, now, now, int(self._aead is not None)),
            )
        return self.status(artifact_id)

    def write(
        self, artifact_id: str, offset: int, data: bytes, *, allowed: Callable[[], bool] = lambda: True
    ) -> int:
        """Append one chunk at exactly ``offset``. Returns the new ``received``. ``allowed`` is asked right
        before the commit: bytes written for a refused chunk lie past ``received`` and are cut next time."""
        with self._db.transaction() as conn:
            row = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
            if row is None:
                raise ArtifactError(f"Artefakt {artifact_id} unbekannt")
            if row["upload_state"] not in ("pending", "partial"):
                raise ArtifactError(
                    f"Artefakt {artifact_id} nimmt keine Daten mehr an ({row['upload_state']})"
                )
            if offset != row["received"]:
                raise WrongOffset(row["received"])
            if offset + len(data) > row["size"]:
                raise ArtifactError("Mehr Daten als angekündigt")
            if not data:  # no progress, but would rewrite the part (Codex r3.03)
                raise ArtifactError("Leerer Block")
            if bool(row["sealed"]) != (self._aead is not None):
                raise ArtifactError("Artefakt wurde mit einem anderen Speicher-Format begonnen")
            if self._aead is not None and len(data) > MAX_RECORD:
                raise ArtifactError(f"Block zu groß (max. {MAX_RECORD // (1024 * 1024)} MiB)")
            if self._aead is not None and not self._records_left(row, offset, data):
                raise ArtifactError(f"Zu viele kleine Blöcke — bitte Blöcke ab {RECORD_MIN} Bytes senden")
            part = self._part(artifact_id)
            created = not part.exists()
            with open(part, "r+b" if part.exists() else "wb") as fh:
                if self._aead is None:
                    fh.truncate(offset)
                    fh.seek(offset)
                    fh.write(data)
                    stored = offset + len(data)
                else:
                    stored = row["stored"] or len(MAGIC)
                    fh.truncate(stored)
                    fh.seek(0)
                    fh.write(MAGIC)  # rewritten each time: a crash may have cut the file before it
                    fh.seek(stored)
                    record = self._record(artifact_id, offset, data)
                    fh.write(record)
                    stored += len(record)
                fh.flush()
                os.fsync(fh.fileno())
            if created or offset == 0:  # also a part a crash left before its first commit
                _sync_dir(part.parent)  # the new name survives a power cut too (26.03)
            if not allowed():
                raise Stopped("Not-Aus aktiv oder Gerät gesperrt — Block nicht angenommen")
            received = offset + len(data)
            conn.execute(
                "UPDATE artifacts SET received=?, stored=?, upload_state='partial', updated_at=?"
                " WHERE artifact_id=?",
                (received, stored, to_wire(self._clock()), artifact_id),
            )
        return received

    def finish(self, artifact_id: str, *, allowed: Callable[[], bool] = lambda: True) -> dict[str, Any]:
        """Check size and SHA-256: ``verified`` (the file is final) or ``failed`` (bytes deleted).
        One finisher per artifact; a retry ``begin`` waits for it too, so a late finisher never deletes or
        fails the retry's bytes (Codex 36.03). ``allowed`` is asked before any rename or commit."""
        with self._lock(artifact_id):
            return self._finish(artifact_id, allowed)

    def _finish(self, artifact_id: str, allowed: Callable[[], bool]) -> dict[str, Any]:
        row = self._row(artifact_id)
        if row["upload_state"] == "verified":
            return self.status(artifact_id)
        if row["received"] != row["size"]:
            raise ArtifactError(f"Upload unvollständig ({row['received']} von {row['size']} Bytes)")
        with self._db.transaction() as conn:  # not „abandoned“ for the daily cleanup while hashing (26.04)
            conn.execute(
                "UPDATE artifacts SET updated_at=? WHERE artifact_id=?", (to_wire(self._clock()), artifact_id)
            )
        part = self._part(artifact_id)
        final = self._file(artifact_id)
        if row["size"] and not part.exists() and final.exists():
            part = final  # a crash hit between rename and commit: check the final file and commit now
        digest, total = hashlib.sha256(), 0
        try:
            if row["size"]:
                for block in self._plain(artifact_id, part, sealed=bool(row["sealed"]), size=row["size"]):
                    digest.update(block)
                    total += len(block)
        except ArtifactError:
            total = -1  # tampered or unreadable records: failed
        ok = total == row["size"] and digest.hexdigest() == row["sha256"]
        # publish in ONE transaction (r1.03): the row is re-read and the guard asked with the lock held, so
        # a stop or revocation that came while the database lock was awaited still holds
        with self._db.transaction() as conn:
            now_row = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
            if now_row is None or now_row["upload_state"] not in ("pending", "partial"):
                raise ArtifactError(f"Artefakt {artifact_id} wurde inzwischen geändert")
            if not allowed():  # stopped while 2 GB were hashed: nothing renamed, deleted or published
                raise Stopped("Not-Aus aktiv oder Gerät gesperrt — Upload nicht abgeschlossen")
            if ok:
                if not row["size"]:
                    with open(final, "wb") as fh:
                        fh.write(MAGIC if self._aead is not None else b"")
                        fh.flush()
                        os.fsync(fh.fileno())
                elif part != final:
                    os.replace(part, final)
                _sync_dir(final.parent)  # „verified“ only for a name that survives a power cut (26.03)
            else:  # both names: a final file a crash left must not outlive the freed reservation (r3.03)
                self._part(artifact_id).unlink(missing_ok=True)
                final.unlink(missing_ok=True)
                _sync_dir(final.parent)  # gone for good before „failed“ frees its reservation (r2.04)
            conn.execute(
                "UPDATE artifacts SET upload_state=?, updated_at=? WHERE artifact_id=?",
                ("verified" if ok else "failed", to_wire(self._clock()), artifact_id),
            )
        return self.status(artifact_id)

    # --- lifecycle -----------------------------------------------------------------------------------

    def mark_posted(self, artifact_id: str) -> None:
        """Posted: keep it 14 more days (re-posts, analytics), then ``cleanup`` removes it."""
        self._verified(artifact_id)  # only verified artifacts get posted
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE artifacts SET retention_until=? WHERE artifact_id=?",
                (to_wire(self._clock() + RETENTION_AFTER_POST), artifact_id),
            )

    def cleanup(self, allowed: Callable[[], bool] = lambda: True) -> list[str]:
        """Daily job: expired artifacts, abandoned uploads and failed leftovers go. Returns removed ids.
        ``allowed`` (the Not-Aus) is asked inside the lock, right before every single deletion: a stop that
        came while waiting for the lock still holds, and ends the run right there."""
        now = self._clock()
        removed: list[str] = []
        for candidate in self._db.query("SELECT artifact_id FROM artifacts"):
            artifact_id = candidate["artifact_id"]
            with self._lock(artifact_id), self._db.transaction() as conn:
                row = conn.execute("SELECT * FROM artifacts WHERE artifact_id=?", (artifact_id,)).fetchone()
                if row is None:
                    continue
                expired = row["retention_until"] is not None and from_wire(row["retention_until"]) <= now
                abandoned = row["upload_state"] in ("pending", "partial") and (
                    from_wire(row["updated_at"]) + ABANDONED_AFTER <= now
                )
                if not (expired or abandoned or row["upload_state"] == "failed"):
                    continue
                if not allowed():
                    break  # nothing changed in this transaction
                conn.execute("DELETE FROM artifacts WHERE artifact_id=?", (artifact_id,))
                self._file(artifact_id).unlink(missing_ok=True)
                self._part(artifact_id).unlink(missing_ok=True)
                _sync_dir(self._root)  # the files are gone for good BEFORE the row is (Codex 36.05)
            removed.append(artifact_id)
        if allowed():
            self._sweep_orphans(allowed)
        return removed

    def _sweep_orphans(self, allowed: Callable[[], bool]) -> None:
        """Store files no row knows (an older crash between unlink and commit) — counted nowhere, so they
        go. Inside one transaction: ``begin``/``write`` wait, so no new part can appear meanwhile."""
        with self._db.transaction() as conn:
            if not allowed():  # a stop that came while the database lock was awaited (Codex r3.02)
                return
            known = set()
            # a failed row owns no file: one a power cut brought back goes too (r2.04)
            for row in conn.execute("SELECT artifact_id FROM artifacts WHERE upload_state != 'failed'"):
                known |= {self._file(row["artifact_id"]).name, self._part(row["artifact_id"]).name}
            gone = [p for p in self._root.iterdir() if _NAME.fullmatch(p.name) and p.name not in known]
            deleted = False
            for path in gone:
                if not allowed():  # a stop during the sweep ends it right there (r4.02)
                    break
                path.unlink(missing_ok=True)
                deleted = True
            if deleted:
                _sync_dir(self._root)
