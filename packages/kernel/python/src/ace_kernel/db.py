"""SQLite access shared by the kernel stores. The core on the VPS opens its database encrypted (SQLCipher,
PLAN §12 „Verschlüsselung at rest“): ``Database(path, key=<64 hex>)``; without a key it is plain SQLite."""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

#: a raw 256-bit SQLCipher key as 64 hex digits (no passphrase, no PBKDF2 — the key itself is random)
_KEY = re.compile(r"[0-9a-f]{64}")
#: the first 16 bytes of every unencrypted SQLite file; an SQLCipher file starts with its random salt
PLAIN_HEADER = b"SQLite format 3\x00"


class DatabaseKeyError(Exception):
    """The encrypted database does not open with this key — or the file is not encrypted at all."""


def is_plain(path: Path | str) -> bool:
    """True if ``path`` is an existing, unencrypted SQLite file."""
    try:
        with open(path, "rb") as f:
            return f.read(16) == PLAIN_HEADER
    except FileNotFoundError:
        return False


def _encrypted_file(path: Path | str) -> bool:
    """An existing, non-empty file that is not plain SQLite: SQLCipher (or garbage — neither opens plain)."""
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except FileNotFoundError:
        return False
    return bool(head) and head != PLAIN_HEADER


def _check_key(key: str) -> str:
    if not _KEY.fullmatch(key):  # only hex reaches the PRAGMA: no quoting, no injection
        raise ValueError("Datenbank-Schlüssel muss aus 64 Hex-Zeichen bestehen")
    return key


def _cipher_connect(target: str, key: str | None, *, timeout: float = 10) -> Any:
    """An SQLCipher connection (``sqlcipher3``) — keyed if ``key`` is given, which must come first."""
    import sqlcipher3  # only the core needs it (dependency of ace-core)

    conn = sqlcipher3.connect(target, check_same_thread=False, isolation_level=None, timeout=timeout)
    conn.execute("PRAGMA cipher_log_level = NONE")  # no SQLCipher diagnostics on stderr/the journal
    conn.execute("PRAGMA temp_store = MEMORY")  # sorts/temp tables never land on disk in plain text
    if key is not None:
        conn.execute(f"PRAGMA key = \"x'{_check_key(key)}'\"")
    return conn


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class Database:
    def __init__(self, path: Path | str = ":memory:", *, key: str | None = None) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.encrypted = key is not None
        if key is None:
            if str(path) != ":memory:" and _encrypted_file(path):
                raise DatabaseKeyError(f"{Path(path).name} ist verschlüsselt (Schlüssel nötig: --encrypted)")
            # isolation_level=None: autocommit; writes use explicit BEGIN IMMEDIATE transactions.
            self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None, timeout=10)
            self._conn.row_factory = sqlite3.Row
        else:
            if str(path) != ":memory:" and is_plain(path):
                raise DatabaseKeyError(
                    f"{Path(path).name} ist nicht verschlüsselt (erst: ace-core db encrypt)"
                )
            import sqlcipher3

            self._conn = _cipher_connect(str(path), key)
            try:  # the first read proves the key: a wrong one reads garbage → "file is not a database"
                self._conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            except sqlcipher3.DatabaseError:
                self._conn.close()
                raise DatabaseKeyError(f"{Path(path).name}: Schlüssel passt nicht") from None
            self._conn.row_factory = sqlcipher3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")

    def script(self, sql: str) -> None:
        with self._lock:
            self._conn.executescript(sql)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE: one writer at a time, so read-check-write sequences are atomic
        across threads and processes."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params))

    def snapshot(self, max_bytes: int | None = None) -> bytes:
        """The whole database as one consistent, UNENCRYPTED copy in bytes — for the age-encrypted backups to
        the PC; nothing is written to disk. ``max_bytes``: stops (``ValueError``) as soon as the copy grows
        bigger; the finished copy is checked once more (another process may write meanwhile)."""
        with self._lock:
            if self.encrypted:
                data = bytearray(self._plain_copy(max_bytes))
            else:
                data = bytearray(self._backup_copy(max_bytes))
        # the header still says WAL (bytes 18/19 = 2): such a database cannot be opened from bytes or as a
        # single file without its -wal sidecar. 1/1 = rollback journal (as `PRAGMA journal_mode=DELETE` sets).
        if len(data) >= 20 and data[18] == 2 and data[19] == 2:
            data[18] = data[19] = 1
        if max_bytes is not None and len(data) > max_bytes:
            raise ValueError("Datenbank größer als erlaubt")
        return bytes(data)

    def _backup_copy(self, max_bytes: int | None) -> bytes:
        """Plain SQLite: backup API → memory → serialize."""
        page = self._conn.execute("PRAGMA page_size").fetchone()[0]

        def bounded(status: int, remaining: int, total: int) -> None:
            if max_bytes is not None and total * page > max_bytes:
                raise ValueError("Datenbank größer als erlaubt")

        copy = sqlite3.connect(":memory:")
        try:
            self._conn.backup(copy, pages=256, progress=bounded)  # at most 256 pages beyond the budget
            return copy.serialize()
        finally:
            copy.close()

    def _plain_copy(self, max_bytes: int | None) -> bytes:
        """SQLCipher: its backup API cannot copy between encrypted and plain databases, and ``sqlcipher3`` has
        no ``serialize``/``iterdump`` — so schema and rows are copied (``_copy_database``) into a plain
        in-memory database, inside ONE read transaction (a consistent state, also against other processes)."""
        src = self._conn

        def check(conn: Any) -> None:
            if max_bytes is None:
                return
            pages = int(conn.execute("PRAGMA page_count").fetchone()[0])  # SQLCipher: page_size is text
            if pages * int(conn.execute("PRAGMA page_size").fetchone()[0]) > max_bytes:
                raise ValueError("Datenbank größer als erlaubt")

        copy = sqlite3.connect(":memory:", isolation_level=None)
        try:
            # the copy is plain: index builds must sort in memory, never in a temp file on disk (Codex)
            copy.execute("PRAGMA temp_store = MEMORY")
            if int(copy.execute("PRAGMA temp_store").fetchone()[0]) != 2:
                raise RuntimeError("SQLite kann temp_store=MEMORY nicht — keine Sicherung")
            src.execute("BEGIN")  # deferred: the first read pins one snapshot (WAL) until COMMIT
            try:
                check(src)
                _copy_database(src, copy, check)
            finally:
                src.execute("COMMIT")
            check(copy)
            return copy.serialize()
        finally:
            copy.close()

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def encrypt_file(path: Path | str, key: str) -> str:
    """Turn an unencrypted SQLite file into an SQLCipher one in place (M5d). The core must be stopped.

    Returns ``"neu"`` (no file yet — the core creates it encrypted), ``"schon verschlüsselt"`` (opens with
    this key) or ``"verschlüsselt"``. The source is locked exclusively for the whole run; the new file is
    written next to it (``_copy_database``: rowids kept), checked (integrity, SHA-256 over every row incl.
    its rowid, schema version) and only then moved over it — on Linux while the old file is still locked, so
    no write can slip in between. Any failure leaves the old file as it was."""
    _check_key(key)
    path = Path(path)
    if not path.exists():
        return "neu"
    if not is_plain(path):
        Database(path, key=key).close()  # raises DatabaseKeyError for a foreign key or a broken file
        return "schon verschlüsselt"
    tmp = path.with_name(path.name + ".enc-tmp")
    _drop(tmp)
    src = _lock_plain(path)
    try:
        try:
            ok = _write_checked(src, tmp, key)
        except BaseException:
            _drop(tmp)  # a half-written copy never stays behind
            raise
        if not ok or is_plain(tmp):
            _drop(tmp)
            raise RuntimeError("verschlüsselte Kopie stimmt nicht — die alte Datei bleibt unverändert")
        if os.name != "nt":
            os.replace(tmp, path)  # the old file is still locked by ``src`` until here
    finally:
        src.close()
    if os.name == "nt":
        os.replace(tmp, path)  # Windows cannot replace an open file (only the PC's tests run here)
    return "verschlüsselt"


def _drop(db: Path) -> None:
    for f in (db, Path(f"{db}-wal"), Path(f"{db}-shm"), Path(f"{db}-journal")):
        f.unlink(missing_ok=True)


def _lock_plain(path: Path) -> Any:
    """The plain file, opened through SQLCipher without a key and locked exclusively until ``close()``."""
    src = _cipher_connect(str(path), None, timeout=1)
    try:
        # leaving WAL checkpoints and removes the -wal, and only works when nobody else has the file open;
        # with locking_mode=EXCLUSIVE the lock taken by BEGIN EXCLUSIVE stays until the connection closes
        if src.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise RuntimeError(f"{path.name} ist noch geöffnet — erst ace-core stoppen")
        src.execute("PRAGMA locking_mode=EXCLUSIVE")
        src.execute("BEGIN EXCLUSIVE")
        src.execute("COMMIT")
        if Path(f"{path}-wal").exists():  # the switch must have checkpointed everything
            raise RuntimeError(f"{path.name}: WAL nicht vollständig übernommen")
    except Exception as exc:  # sqlcipher3's own OperationalError, not sqlite3's
        src.close()
        if "locked" in str(exc) or "busy" in str(exc):
            raise RuntimeError(f"{path.name} ist noch geöffnet — erst ace-core stoppen") from None
        raise
    return src


def _write_checked(src: Any, tmp: Path, key: str) -> bool:
    """Copy ``src`` into a new SQLCipher file ``tmp``; True if it holds exactly the same data."""
    dst = _cipher_connect(str(tmp), key)
    try:
        dst.execute("BEGIN")
        _copy_database(src, dst, lambda conn: None)
        dst.execute("COMMIT")
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            return False
        if _table_digests(dst) != _table_digests(src):
            return False
        version = int(src.execute("PRAGMA user_version").fetchone()[0])
        return int(dst.execute("PRAGMA user_version").fetchone()[0]) == version
    finally:
        dst.close()


def _rowid(conn: Any, table: str) -> str:
    """A name that still means the hidden rowid (a column may be called ``rowid``)."""
    names = {str(r[1]).lower() for r in conn.execute(f"PRAGMA table_xinfo({_quote(table)})")}
    for alias in ("rowid", "_rowid_", "oid"):
        if alias not in names:
            return alias
    raise RuntimeError(f"Tabelle {table}: rowid ist überdeckt — Kopie nicht möglich")


def _copy_database(src: Any, dst: Any, check: Any) -> None:
    """Schema and rows of ``src`` (main) into the empty ``dst``. Rowids are kept — queues and relays read in
    ``ORDER BY rowid`` (SQLCipher's own ``sqlcipher_export`` renumbers them). AUTOINCREMENT counters and the
    schema version come along; indexes and triggers are created after the rows (no trigger fires).
    ``check(dst)`` runs after every batch (size limit)."""
    query = "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid"
    schema = [tuple(r) for r in src.execute(query)]
    rowless = {r[1] for r in src.execute("PRAGMA main.table_list") if r[2] == "table" and r[4]}
    tables = [(n, sql) for kind, n, sql in schema if kind == "table" and not n.startswith("sqlite_")]
    for _, sql in tables:
        dst.execute(sql)
    for name, _ in tables:
        # table_xinfo column 6 = hidden: 0 normal; generated columns (2/3) are computed
        cols = [_quote(r[1]) for r in src.execute(f"PRAGMA table_xinfo({_quote(name)})") if r[6] == 0]
        if name not in rowless:
            cols = [_rowid(src, name), *cols]
        names, marks = ", ".join(cols), ", ".join("?" * len(cols))
        rows = src.execute(f"SELECT {names} FROM {_quote(name)}")
        insert = f"INSERT INTO {_quote(name)} ({names}) VALUES ({marks})"
        while batch := rows.fetchmany(500):
            dst.executemany(insert, [tuple(r) for r in batch])
            check(dst)
    if any(name == "sqlite_sequence" for _, name, _ in schema):  # AUTOINCREMENT counters
        dst.execute("DELETE FROM sqlite_sequence")
        sequence = [tuple(r) for r in src.execute("SELECT name, seq FROM sqlite_sequence")]
        dst.executemany("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", sequence)
    for kind, name, sql in schema:
        if kind != "table" and not name.startswith("sqlite_"):
            dst.execute(sql)
    dst.execute(f"PRAGMA user_version = {int(src.execute('PRAGMA user_version').fetchone()[0])}")


def _table_digests(conn: Any) -> dict[str, str]:
    """Per table: SHA-256 over every row INCLUDING its rowid, in a fixed order (rowid, or the key of a
    WITHOUT ROWID table) — the copy must hold the same values and the same rowids, not just as many rows."""
    rowless = {r[1] for r in conn.execute("PRAGMA main.table_list") if r[2] == "table" and r[4]}
    query = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    digests = {}
    for (name,) in [tuple(r) for r in conn.execute(query)]:
        if name in rowless:
            select = f"SELECT * FROM {_quote(name)}"
        else:
            rowid = _rowid(conn, name)
            select = f"SELECT {rowid}, * FROM {_quote(name)} ORDER BY {rowid}"
        h = hashlib.sha256()
        for row in conn.execute(select):
            h.update(repr(tuple(row)).encode("utf-8"))
        digests[name] = h.hexdigest()
    return digests
