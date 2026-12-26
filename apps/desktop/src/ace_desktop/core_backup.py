"""The core's encrypted backups, kept on the PC (PLAN §12/§13, M5 „age-Backups zum PC — Backup lässt sich am
PC entschlüsseln“).

* Key: an age X25519 identity, created once (``ace core-backup key``) and kept ONLY in the Windows Credential
  Manager (``ACE_CORE_BACKUP_KEY``). Its public half goes to the server (``setup.sh backup-key age1…``); the
  server can then encrypt to the PC but never decrypt. Lost key = old backups unreadable (they stay useless,
  not dangerous); a new key works for every backup after it.
* Pull: ``GET /backups/core`` through ``core_link.pinned_target`` (enrolled node, pinned certificate, no
  redirect), never unpacked by HTTP, at most ``MAX_BYTES``; the SHA-256 header must match. Before it counts it
  is decrypted in memory and SQLite's ``quick_check`` must say ``ok`` — only then is it written
  (atomically) to ``data/core-backups/``. The newest ``KEEP`` stay.
* Restore (by hand, Runbook): ``ace core-backup open <file> <ziel.db>`` writes the decrypted database.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import sqlite3
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp

from . import keys

KEY_NAME = "ACE_CORE_BACKUP_KEY"
FOLDER = "core-backups"
KEEP = 14
#: the core's database is a few MB; with ciphertext + plaintext + SQLite's copy in memory this stays small
MAX_BYTES = 64 * 1024 * 1024
_KEY_LOCK = Path(tempfile.gettempdir()) / "ace-core-backup-key.lock"
#: SQLite's check of one backup: at most this many x 1000 virtual-machine steps and this many seconds
CHECK_STEPS = 200_000
CHECK_SECONDS = 20.0


class BackupError(RuntimeError):
    pass


def identity(*, create: bool = False) -> Any:
    """The PC's age identity from the vault; ``create`` makes one the first time. None = none yet."""
    from pyrage import x25519

    stored = keys.get(KEY_NAME)
    if stored:
        try:
            return x25519.Identity.from_str(stored.strip())
        except Exception as exc:  # noqa: BLE001 — pyrage raises its own types
            raise BackupError("Backup-Schlüssel im Windows-Tresor ist kaputt") from exc
    if not create:
        return None
    with _key_lock():  # two `ace core-backup key` at once must not each hand out a different key (Codex)
        stored = keys.get(KEY_NAME)
        if stored:
            return identity()
        made = x25519.Identity.generate()
        keys.store(KEY_NAME, str(made))
        if keys.get(KEY_NAME) != str(made):  # read back: only a key that is really stored may go out
            raise BackupError("Backup-Schlüssel ließ sich nicht im Windows-Tresor speichern")
        return made


class _key_lock:  # noqa: N801 — used as a context manager
    """Across processes and threads: an OS byte-range lock on a lock file (msvcrt / fcntl) — the OS frees it
    when the holder ends, so there is no stale file to take over (Codex)."""

    def __enter__(self) -> None:
        self._fh = open(_KEY_LOCK, "a+b")  # noqa: SIM115 — closed in __exit__
        deadline = time.monotonic() + 10
        while True:
            try:
                _lock_byte(self._fh.fileno(), on=True)
                return
            except OSError:
                if time.monotonic() > deadline:
                    self._fh.close()
                    raise BackupError(
                        "Backup-Schlüssel wird gerade von einem anderen Aufruf angelegt"
                    ) from None
                time.sleep(0.05)

    def __exit__(self, *exc: object) -> None:
        try:
            _lock_byte(self._fh.fileno(), on=False)
        finally:
            self._fh.close()


def _lock_byte(fd: int, *, on: bool) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK if on else msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if on else fcntl.LOCK_UN)


def recipient() -> str:
    """The public key for the server (``setup.sh backup-key``) — creates the identity if there is none."""
    return str(identity(create=True).to_public())


def open_copy(blob: bytes, who: Any) -> bytes:
    """Decrypt and check: the plain database bytes, or ``BackupError``."""
    import pyrage

    try:
        plain = pyrage.decrypt(blob, [who])
    except Exception as exc:  # noqa: BLE001 — wrong key, damaged file
        raise BackupError("Sicherung lässt sich mit diesem Schlüssel nicht entschlüsseln") from exc
    db = sqlite3.connect(":memory:")
    try:
        # the content decides nothing here (Codex): its schema's expressions are not trusted and not run
        # (CHECK off; quick_check checks pages, records and NOT NULL but never evaluates index expressions —
        # measured: a hostile expression index costs integrity_check 10 s, quick_check 0 s), no value may grow
        # beyond the backup itself, and the check has a step and a time budget
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA ignore_check_constraints=ON")
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_BYTES)
        budget = {"left": CHECK_STEPS, "until": time.monotonic() + CHECK_SECONDS}

        def tick() -> int:
            budget["left"] -= 1
            return 1 if budget["left"] < 0 or time.monotonic() > budget["until"] else 0  # non-zero = stop

        db.set_progress_handler(tick, 1000)
        db.deserialize(plain)
        verdict = db.execute("PRAGMA quick_check").fetchone()
    except sqlite3.Error as exc:  # also an interrupted or limited check
        raise BackupError("Sicherung ist keine lesbare Datenbank") from exc
    finally:
        db.close()
    if verdict is None or verdict[0] != "ok":
        raise BackupError("Sicherung ist beschädigt (quick_check)")
    return plain


def read_backup(path: Path) -> bytes:
    """A backup file — refused unread when it is bigger than any real one can be."""
    with open(path, "rb") as fh:  # read at most one byte past the limit, whatever the size claims (Codex)
        data = fh.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise BackupError(f"{path.name} ist größer als jede echte Sicherung — nicht geöffnet")
    return data


def folder(data: Path) -> Path:
    return data / FOLDER


def newest(data: Path) -> Path | None:
    found = sorted(folder(data).glob("core-*.age"))
    return found[-1] if found else None


def inventory(data: Path, who: Any) -> list[tuple[Path, str | None]]:
    """Every backup on the PC, oldest first, with ``None`` when it opens with today's key — or why not.
    After the move to the new Windows account (21.10.) the old age key is gone: backups sealed for it stay
    unreadable (plan-audit 3.25). Only names, sizes and verdicts — never content."""
    found: list[tuple[Path, str | None]] = []
    for path in sorted(folder(data).glob("core-*.age")):
        try:
            open_copy(read_backup(path), who)
        except BackupError as exc:
            found.append((path, str(exc)))
        else:
            found.append((path, None))
    return found


def _keep(data: Path, path: Path, blob: bytes) -> None:
    target = folder(data)
    target.mkdir(parents=True, exist_ok=True)
    tmp = target / f".{path.name}.{uuid.uuid4().hex}"
    try:
        with open(tmp, "xb") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    for old in sorted(target.glob("core-*.age"))[:-KEEP]:
        old.unlink(missing_ok=True)


async def pull(
    data: Path,
    *,
    link: dict[str, Any] | None = None,
    whois: Any = None,
    http: aiohttp.ClientSession | None = None,
    now: datetime | None = None,
) -> Path:
    """Fetch, check and keep one backup of the core. Returns its file; raises ``BackupError`` /
    ``core_link.LinkConfigError`` (nothing kept)."""
    from .core_link import pinned_target

    who = identity()
    if who is None:
        raise BackupError("kein Backup-Schlüssel — erst `ace core-backup key` (Runbook)")
    core = await pinned_target(link, whois)
    headers = {
        "X-Ace-Device": core.device,
        "Authorization": f"Bearer {core.token}",
        "Accept-Encoding": "identity",
    }
    own = http is None
    session = http or aiohttp.ClientSession()
    try:
        request = session.get(f"{core.base}/backups/core", headers=headers, ssl=core.pin,
                              allow_redirects=False, auto_decompress=False)  # fmt: skip
        async with request as response:
            if response.status == 404:
                raise BackupError("Server hat noch keinen Backup-Schlüssel (`setup.sh backup-key`, Runbook)")
            if response.status != 200:
                raise BackupError(f"Core antwortet {response.status}")
            if response.headers.get("Content-Encoding", "identity").strip().lower() not in ("", "identity"):
                raise BackupError("Core-Antwort gepackt — abgebrochen")
            expected = response.headers.get("X-Ace-Sha256", "")
            blob = bytearray()
            while part := await response.content.read(min(1 << 20, MAX_BYTES + 1 - len(blob))):
                blob += part
                if len(blob) > MAX_BYTES:
                    raise BackupError("Sicherung größer als erlaubt — abgebrochen")
    except aiohttp.ClientError as exc:  # its text may quote raw answer bytes: only the kind (as for uploads)
        raise BackupError(f"Verbindung zum Core gestört ({type(exc).__name__})") from None
    finally:
        if own:
            await session.close()
    sealed = bytes(blob)
    del blob  # one copy of the ciphertext is enough
    stamp = (now or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%d-%H%M%S")
    path = folder(data) / f"core-{stamp}.age"
    # hashing, decrypting, SQLite's check and the disk off the event loop: Ace keeps listening meanwhile
    await asyncio.to_thread(_check_and_keep, data, path, sealed, expected, who)
    return path


def _check_and_keep(data: Path, path: Path, sealed: bytes, expected: str, who: Any) -> None:
    if _sha256(sealed) != expected.strip().lower():
        raise BackupError("Sicherung unterwegs verändert (SHA-256 passt nicht)")
    open_copy(sealed, who)  # only a backup the PC can really read counts; the plaintext is dropped at once
    _keep(data, path, sealed)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def restore(source: Path, target: Path) -> int:
    """Decrypt ``source`` into a NEW file ``target`` (never over an existing one). Returns its size."""
    who = identity()
    if who is None:
        raise BackupError("kein Backup-Schlüssel im Windows-Tresor")
    plain = open_copy(read_backup(source), who)
    with open(target, "xb") as fh:  # never over an existing file
        try:
            fh.write(plain)
            fh.flush()
            os.fsync(fh.fileno())
        except BaseException:
            fh.close()
            target.unlink(missing_ok=True)  # no half-written database left behind (Codex)
            raise
    return len(plain)
