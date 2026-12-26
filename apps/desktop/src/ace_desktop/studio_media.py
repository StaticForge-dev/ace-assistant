"""The finished AI video into Ace's own folder, for the media window (PLAN §13b „Ergebnis ins Media-Fenster“).

Higgsfield answers with a link; the HUD plays only LOCAL files (``hud/media.py``). The link comes out of a
tool answer, so the download is fenced in code:

* https on port 443 only, no user/password in the link; EVERY address — the first and each redirect —
  must be Higgsfield's own (``*.higgsfield.ai``, Codex studio r1): a storage host elsewhere means link only
  (upgrade: name that host here once a real run shows it);
* every address a host name resolves to must be public (``is_global``: no LAN, loopback, link-local,
  Tailscale/CGNAT) and the connection goes to exactly the checked address (no second DNS answer);
* at most ``MAX_BYTES``, ``MAX_REDIRECTS`` hops, a socket timeout and an overall deadline; the kill switch
  (``go``) and the deadline are asked before the name lookup, before each connection, after the headers and
  between reads, AND a watch thread shuts the open connection the moment either trips — a server that
  trickles its headers or chunk lines cannot hold Ace (Codex studio r2; the name lookup itself and a
  connection attempt are bounded only by the socket timeout);
* a body shorter than its ``Content-Length`` is incomplete, never a video; any HTTP protocol error is a
  ``FetchError`` (the window then shows the link);
* the file must BE a video: MP4/MOV (``ftyp``) or WebM (EBML) by its first bytes, whatever the server says;
* written to ``<name>.part`` first and renamed when complete; the newest ``KEEP`` videos stay.

Anything else → ``FetchError`` (German, for the HUD): the window then shows the link only.
"""

from __future__ import annotations

import http.client
import ipaddress
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

MAX_BYTES = 300 * 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT_S = 10.0
DEADLINE_S = 600.0
KEEP = 20
CHUNK = 256 * 1024
#: every hop must point here (the answer of Higgsfield's own tool)
HOSTS = ("higgsfield.ai",)
_TYPES = ("video/mp4", "video/webm", "video/quicktime", "application/octet-stream", "binary/octet-stream")
_SUFFIXES = (".mp4", ".mov", ".webm")

Resolve = Callable[[str], list[str]]
Connect = Callable[[str, str, float], Any]


class FetchError(RuntimeError):
    """German, goes to Noah as is."""


def _resolve(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]


class _Pinned(http.client.HTTPSConnection):
    """HTTPS to ONE already checked address; the certificate is still checked against the host name."""

    def __init__(self, host: str, ip: str, timeout: float, port: int = 443) -> None:
        self._tls = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=self._tls)
        self._ip, self._port = ip, port
        self._raw: Any = None
        self._aborted = False
        self._guard = threading.Lock()

    def _publish(self, sock: Any) -> None:
        """The socket becomes abortable — or, if the watch already fired, is shut at once (Codex r4)."""
        with self._guard:
            self._raw = sock
            aborted = self._aborted
        if aborted:
            _shut(sock)
            raise OSError("Verbindung abgebrochen")

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self._port), self.timeout)
        self._publish(sock)  # abortable from the first moment
        # published BEFORE the handshake: wrap_socket takes over the plain socket's descriptor, so a stalled
        # handshake must be cut through the TLS socket itself (Codex studio r5)
        tls = self._tls.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
        self._publish(tls)
        end = time.monotonic() + (self.timeout or TIMEOUT_S)
        tls.settimeout(0.25)
        while True:
            if self._aborted:
                raise OSError("Verbindung abgebrochen")
            try:
                tls.do_handshake()
                break
            except (TimeoutError, ssl.SSLWantReadError, ssl.SSLWantWriteError):
                if time.monotonic() > end:
                    raise TimeoutError("TLS-Handshake dauert zu lange") from None
        tls.settimeout(self.timeout)
        self.sock = tls

    def abort(self) -> None:
        """From the watch thread: a blocked read on this connection fails at once. Its own reference — for a
        ``Connection: close`` answer http.client clears ``self.sock`` while the response still reads from the
        socket (Codex studio r3); latched — a connection still being set up is shut when it is ready (r4)."""
        with self._guard:
            self._aborted = True
            sock = self._raw
        _shut(sock)


def _shut(sock: Any) -> None:
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _connect(host: str, ip: str, timeout: float) -> Any:
    return _Pinned(host, ip, timeout)


def _higgsfield(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in HOSTS)


def vet(url: str, resolve: Resolve = _resolve) -> tuple[str, str, str]:
    """(host, public address, path + query) of an allowed link — or ``FetchError``."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise FetchError("Video-Adresse ist ungültig.") from None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or not host or port not in (None, 443) or parts.username or parts.password:
        raise FetchError("Video-Adresse ist nicht erlaubt (nur https ohne Anmeldedaten).")
    if not _higgsfield(host):
        raise FetchError("Video-Adresse ist nicht von Higgsfield.")
    try:
        addresses = {ipaddress.ip_address(a.split("%", 1)[0]) for a in resolve(host)}
    except (OSError, ValueError):
        raise FetchError("Video-Server nicht gefunden.") from None
    if not addresses or any(not a.is_global for a in addresses):
        raise FetchError("Video-Server liegt nicht im öffentlichen Netz — nicht geladen.")
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return host, str(sorted(addresses, key=str)[0]), target


def _check(go: Callable[[], bool], clock: Callable[[], float], deadline: float) -> None:
    if not go():
        raise FetchError("Laden abgebrochen.")
    if clock() > deadline:
        raise FetchError("Laden dauert zu lange.")


class _Watch:
    """Asks ``go`` and the deadline every ``every`` seconds on its own thread; when one trips it remembers
    why and aborts the connection being watched (``abort()``, else ``close()``)."""

    def __init__(
        self, go: Callable[[], bool], clock: Callable[[], float], deadline: float, every: float
    ) -> None:
        self.reason = ""
        self._go, self._clock, self._deadline, self._every = go, clock, deadline, every
        self._conn: Any = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name="studio-fetch-watch", daemon=True)
        self._thread.start()

    def watch(self, conn: Any) -> None:
        with self._lock:
            self._conn = conn
            tripped = bool(self.reason)
        if tripped:
            _abort(conn)

    def _run(self) -> None:
        while not self._done.wait(self._every):
            try:
                reason = (
                    "Laden abgebrochen."
                    if not self._go()
                    else "Laden dauert zu lange."
                    if self._clock() > self._deadline
                    else ""
                )
            except Exception:  # noqa: BLE001 — a broken check stops the download (fail-closed)
                reason = "Laden abgebrochen."
            if reason:
                with self._lock:
                    self.reason = reason
                    conn = self._conn
                if conn is not None:
                    _abort(conn)
                return

    def stop(self) -> None:
        self._done.set()


def _abort(conn: Any) -> None:
    try:
        abort = getattr(conn, "abort", None)
        (abort or conn.close)()
    except Exception:  # noqa: BLE001 — best effort: the socket timeout still bounds the read
        pass


def _suffix(head: bytes) -> str:
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return ".mov" if head[8:12] == b"qt  " else ".mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return ".webm"
    raise FetchError("Die Datei ist kein Video.")


def fetch_video(
    url: str,
    folder: Path,
    name: str,
    *,
    go: Callable[[], bool] = lambda: True,
    resolve: Resolve = _resolve,
    connect: Connect = _connect,
    clock: Callable[[], float] = time.monotonic,
    max_bytes: int = MAX_BYTES,
    deadline_s: float = DEADLINE_S,
    every: float = 0.25,
) -> Path:
    """Download ``url`` to ``folder/<name><suffix>``; returns the path. ``name``: Ace's own, no path parts."""
    if not name or any(c in name for c in '\\/:*?"<>|') or name.startswith("."):
        raise FetchError("Ungültiger Dateiname.")
    folder.mkdir(parents=True, exist_ok=True)
    deadline = clock() + deadline_s
    watch = _Watch(go, clock, deadline, every)
    try:
        return _fetch(url, folder, name, go, resolve, connect, clock, deadline, max_bytes, watch)
    # Codex studio r2/r4: never past the link fallback (ValueError: e.g. a malformed redirect address)
    except (http.client.HTTPException, OSError, ValueError) as exc:
        raise FetchError(
            watch.reason or f"Verbindung zum Video-Server gestört ({type(exc).__name__})."
        ) from None
    finally:
        watch.stop()


def _fetch(
    url: str,
    folder: Path,
    name: str,
    go: Callable[[], bool],
    resolve: Resolve,
    connect: Connect,
    clock: Callable[[], float],
    deadline: float,
    max_bytes: int,
    watch: _Watch,
) -> Path:
    current = url
    for _hop in range(MAX_REDIRECTS + 1):
        _check(go, clock, deadline)
        host, ip, target = vet(current, resolve)
        _check(go, clock, deadline)
        conn = connect(host, ip, TIMEOUT_S)
        watch.watch(conn)
        try:
            if watch.reason:  # tripped while we were connecting: no request at all (Codex studio r4)
                raise FetchError(watch.reason)
            conn.request("GET", target, headers={"User-Agent": "Ace/2", "Accept": "video/*"})
            resp = conn.getresponse()
            _check(go, clock, deadline)
            if resp.status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location") or ""
                if not location:
                    raise FetchError("Video-Server leitet ohne Ziel weiter.")
                try:
                    current = urljoin(current, location)
                except ValueError:
                    raise FetchError("Video-Weiterleitung ist ungültig.") from None
                continue
            if resp.status != 200:
                raise FetchError(f"Video-Server antwortet {resp.status}.")
            kind = (resp.getheader("Content-Type") or "").split(";", 1)[0].strip().lower()
            if kind not in _TYPES:
                raise FetchError("Der Server liefert kein Video.")
            length = (resp.getheader("Content-Length") or "").strip()
            chunked = bool(getattr(resp, "chunked", False))
            # ASCII digits only („²“ passes isdigit — Codex studio r3); without a length the body must be
            # chunked: a close-delimited body cannot tell a complete video from a cut one
            if length and not (length.isascii() and length.isdigit() and len(length) <= 12):
                raise FetchError("Video-Größe unklar.")
            if not length and not chunked:
                raise FetchError("Video-Größe unklar.")
            expected = int(length) if length else None
            if expected is not None and expected > max_bytes:
                raise FetchError("Video zu groß.")
            return _store(resp, folder, name, go, clock, deadline, max_bytes, expected, watch)
        finally:
            conn.close()
    raise FetchError("Zu viele Weiterleitungen.")


def _store(
    resp: Any,
    folder: Path,
    name: str,
    go: Callable[[], bool],
    clock: Callable[[], float],
    deadline: float,
    max_bytes: int,
    expected: int | None = None,
    watch: _Watch | None = None,
) -> Path:
    part = folder / f"{name}.part"
    size, head = 0, b""

    def still_ok() -> None:  # before AND after every read, the end included (Codex studio r3)
        if watch is not None and watch.reason:
            raise FetchError(watch.reason)
        _check(go, clock, deadline)

    try:
        with open(part, "wb") as out:
            while True:
                still_ok()
                block = resp.read1(CHUNK)  # what has arrived — never waits for a full block
                still_ok()
                if not block:
                    break
                size += len(block)
                if size > max_bytes:
                    raise FetchError("Video zu groß.")
                if len(head) < 12:
                    head += block[: 12 - len(head)]
                out.write(block)
            still_ok()
            out.flush()
            os.fsync(out.fileno())
        still_ok()  # right before the commit: a stop during flush/fsync keeps nothing (Codex studio r4)
        if expected is not None and size != expected:  # Codex studio r2: an early end is no video
            raise FetchError("Video unvollständig geladen.")
        final = folder / (name + _suffix(head))
        os.replace(part, final)
    finally:
        part.unlink(missing_ok=True)
    _prune(folder)
    return final


def _prune(folder: Path, keep: int = KEEP) -> None:
    videos = sorted(
        (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in _SUFFIXES),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in videos[keep:]:
        old.unlink(missing_ok=True)
