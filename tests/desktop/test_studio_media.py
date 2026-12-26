"""PLAN §13b „Ergebnis ins Media-Fenster“: the finished AI video is fetched into Ace's folder — but only from
Higgsfield, only over public hosts, only a real video file (``studio_media``)."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from ace_desktop.studio_media import FetchError, _prune, fetch_video, vet

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 64
URL = "https://cdn.higgsfield.ai/v/abc.mp4?sig=1"
PUBLIC = {
    "cdn.higgsfield.ai": ["104.18.1.1"],
    "store.higgsfield.ai": ["104.18.2.2"],
    "store.example.com": ["93.184.216.34"],
}


class Resp:
    def __init__(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = io.BytesIO(body)
        self._headers = {k.lower(): v for k, v in (headers or {}).items()}

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name.lower())

    def read1(self, n: int) -> bytes:
        return self._body.read(n)


class Net:
    """Fake DNS + HTTPS: ``routes[(host, target)]`` → response; records where each connection went."""

    def __init__(self, routes: dict[tuple[str, str], Resp], dns: dict[str, list[str]] | None = None) -> None:
        self.routes, self.dns, self.connected = routes, dns or PUBLIC, []

    def resolve(self, host: str) -> list[str]:
        if host not in self.dns:
            raise OSError("not found")
        return self.dns[host]

    def connect(self, host: str, ip: str, timeout: float) -> Any:
        self.connected.append((host, ip))
        net = self

        class Conn:
            def request(self, method: str, target: str, headers: dict[str, str]) -> None:
                self.key = (host, target)

            def getresponse(self) -> Resp:
                return net.routes[self.key]

            def close(self) -> None:
                pass

        return Conn()


def video(body: bytes = MP4, kind: str = "video/mp4", **headers: str) -> Resp:
    return Resp(200, body, {"Content-Type": kind, "Content-Length": str(len(body)), **headers})


def fetch(net: Net, tmp_path: Path, url: str = URL, **kw: Any) -> Path:
    return fetch_video(url, tmp_path / "videos", "AI-Video-1", resolve=net.resolve, connect=net.connect, **kw)


def test_a_higgsfield_video_lands_as_a_local_file(tmp_path: Path) -> None:
    net = Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): video()})
    path = fetch(net, tmp_path)
    assert path == tmp_path / "videos" / "AI-Video-1.mp4" and path.read_bytes() == MP4
    assert net.connected == [("cdn.higgsfield.ai", "104.18.1.1")]  # to exactly the checked address
    assert not list((tmp_path / "videos").glob("*.part"))


def test_the_first_link_must_be_higgsfields_and_https(tmp_path: Path) -> None:
    for url in (
        "https://evil.example/v.mp4",
        "https://higgsfield.ai.evil.example/v.mp4",
        "http://cdn.higgsfield.ai/v.mp4",
        "https://user:pw@cdn.higgsfield.ai/v.mp4",
        "https://cdn.higgsfield.ai:8443/v.mp4",
        "file:///C:/Windows/win.ini",
    ):
        with pytest.raises(FetchError):
            vet(url, Net({}).resolve)


@pytest.mark.parametrize("ip", ["10.0.0.5", "127.0.0.1", "192.168.1.2", "100.100.1.1", "169.254.1.1", "::1"])
def test_a_host_that_resolves_into_a_private_net_is_never_contacted(tmp_path: Path, ip: str) -> None:
    net = Net({}, dns={"cdn.higgsfield.ai": ["104.18.1.1", ip]})  # one bad answer is enough
    with pytest.raises(FetchError, match="öffentlichen Netz"):
        fetch(net, tmp_path)
    assert net.connected == []


def test_a_redirect_is_checked_again(tmp_path: Path) -> None:
    to_store = Resp(302, headers={"Location": "https://store.higgsfield.ai/x.mp4"})
    ok = Net(
        {("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): to_store, ("store.higgsfield.ai", "/x.mp4"): video()}
    )
    assert fetch(ok, tmp_path).is_file()  # Higgsfield's own storage host is fine
    elsewhere = Resp(302, headers={"Location": "https://store.example.com/x.mp4"})
    other = Net(
        {("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): elsewhere, ("store.example.com", "/x.mp4"): video()}
    )
    with pytest.raises(FetchError, match="nicht von Higgsfield"):  # Codex studio r1: every hop
        fetch(other, tmp_path)
    assert ("store.example.com", "93.184.216.34") not in other.connected
    to_lan = Resp(302, headers={"Location": "https://lan.higgsfield.ai/x.mp4"})
    bad = Net(
        {("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): to_lan},
        dns={**PUBLIC, "lan.higgsfield.ai": ["192.168.0.1"]},
    )
    with pytest.raises(FetchError, match="öffentlichen Netz"):
        fetch(bad, tmp_path)
    to_http = Net(
        {("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): Resp(301, headers={"Location": "http://x.com/"})}
    )
    with pytest.raises(FetchError, match="https"):
        fetch(to_http, tmp_path)


def test_endless_redirects_stop(tmp_path: Path) -> None:
    loop = Resp(302, headers={"Location": "https://cdn.higgsfield.ai/v/abc.mp4?sig=1"})
    with pytest.raises(FetchError, match="Weiterleitungen"):
        fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): loop}), tmp_path)


@pytest.mark.parametrize(
    ("resp", "match"),
    [
        (Resp(404), "404"),
        (video(kind="text/html"), "kein Video"),
        (video(b"<html>hallo</html>", kind="application/octet-stream"), "kein Video"),
        (video(b""), "kein Video"),
        (video(**{"Content-Length": "999999999999"}), "zu groß"),
        (video(**{"Content-Length": "-1"}), "unklar"),
        (video(**{"Content-Length": "²"}), "unklar"),  # passes isdigit, not int (Codex studio r3)
        (Resp(200, MP4, {"Content-Type": "video/mp4"}), "unklar"),  # close-delimited: no length, no chunks
    ],
)
def test_only_a_real_video_of_bounded_size_is_kept(tmp_path: Path, resp: Resp, match: str) -> None:
    with pytest.raises(FetchError, match=match):
        fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): resp}), tmp_path)
    assert not list((tmp_path / "videos").glob("*"))  # nothing kept, no .part left


def test_a_stream_beyond_the_limit_is_cut_and_nothing_stays(tmp_path: Path) -> None:
    big = video(MP4 + b"\x00" * 2000)  # no Content-Length: the limit counts while reading
    with pytest.raises(FetchError, match="zu groß"):
        fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): big}), tmp_path, max_bytes=1000)
    assert list((tmp_path / "videos").iterdir()) == []


def test_the_kill_switch_and_the_deadline_stop_the_download(tmp_path: Path) -> None:
    route = {("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): video()}
    net = Net(route)
    with pytest.raises(FetchError, match="abgebrochen"):
        fetch(net, tmp_path, go=lambda: False)
    assert net.connected == []  # stopped before any request (Codex studio r1)
    calls = [0]

    def late() -> float:  # the first call sets the deadline, every later one is past it (any thread)
        calls[0] += 1
        return 0.0 if calls[0] == 1 else 10_000.0

    with pytest.raises(FetchError, match="zu lange"):
        fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): video()}), tmp_path, clock=late)
    assert list((tmp_path / "videos").iterdir()) == []


def test_webm_is_recognised_by_its_bytes(tmp_path: Path) -> None:
    path = fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): video(WEBM, kind="video/webm")}), tmp_path)
    assert path.suffix == ".webm"


def test_a_bad_file_name_is_refused(tmp_path: Path) -> None:
    for name in ("..\\x", "a/b", ".hidden", ""):
        with pytest.raises(FetchError):
            fetch_video(URL, tmp_path, name, resolve=Net({}).resolve, connect=Net({}).connect)


def test_only_the_newest_videos_stay(tmp_path: Path) -> None:
    import os

    for i in range(5):
        p = tmp_path / f"v{i}.mp4"
        p.write_bytes(MP4)
        os.utime(p, (1000 + i, 1000 + i))
    (tmp_path / "notiz.txt").write_text("bleibt", "utf-8")
    _prune(tmp_path, keep=2)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["notiz.txt", "v3.mp4", "v4.mp4"]


def test_a_trickling_server_cannot_hold_the_download(tmp_path: Path) -> None:
    """Codex studio r1: reads return what has arrived (read1), so the deadline is checked between them."""
    now = [0.0]

    class Trickle(Resp):
        chunked = True

        def read1(self, n: int) -> bytes:
            now[0] += 60.0  # one byte a minute — never a socket timeout
            return b"\x00"

    slow = Trickle(200, b"", {"Content-Type": "video/mp4"})
    with pytest.raises(FetchError, match="zu lange"):
        fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): slow}), tmp_path, clock=lambda: now[0])
    assert list((tmp_path / "videos").iterdir()) == []


# --- Codex studio r2: real HTTP parsing (http.client against a local socket server) ---------------------


class Server:
    """A one-shot TCP server on 127.0.0.1 whose answer is written by ``reply(conn)``."""

    def __init__(self, reply: Any) -> None:
        import socket
        import threading

        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.done = threading.Event()

        def serve() -> None:
            try:
                conn, _ = self.sock.accept()
                with conn:
                    conn.recv(65536)
                    reply(conn, self.done)
            except OSError:
                pass

        threading.Thread(target=serve, daemon=True).start()

    def close(self) -> None:
        self.done.set()
        self.sock.close()


def plain(server: Server) -> Any:
    """``connect`` for the tests: plain HTTP to the local server (TLS is not what is tested), with abort."""
    import http.client
    import socket

    class Plain(http.client.HTTPConnection):
        raw: Any = None

        def connect(self) -> None:
            super().connect()
            self.raw = self.sock  # like _Pinned: kept even when http.client drops self.sock

        def abort(self) -> None:
            if self.raw is not None:
                try:
                    self.raw.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    return lambda host, ip, timeout: Plain("127.0.0.1", server.port, timeout=timeout)


def real(server: Server, tmp_path: Path, **kw: Any) -> Path:
    resolve = Net({}).resolve  # cdn.higgsfield.ai → a public address; the connection goes to the server
    return fetch_video(URL, tmp_path / "videos", "AI-Video-1", resolve=resolve, connect=plain(server), **kw)


def test_headers_trickled_byte_by_byte_cannot_hold_the_download(tmp_path: Path) -> None:
    import time

    def trickle(conn: Any, done: Any) -> None:
        for byte in b"HTTP/1.1 200 OK" * 1000:
            if done.wait(0.05):
                return
            try:
                conn.sendall(bytes([byte]))
            except OSError:
                return

    server = Server(trickle)
    start = time.monotonic()
    try:
        with pytest.raises(FetchError, match="zu lange"):
            real(server, tmp_path, deadline_s=0.5, every=0.05)
    finally:
        server.close()
    assert time.monotonic() - start < 5  # the watch shut the connection mid-headers


def test_the_kill_switch_stops_a_download_in_the_middle_of_the_headers(tmp_path: Path) -> None:
    import threading

    stop = threading.Event()

    def trickle(conn: Any, done: Any) -> None:
        stop.set()
        while not done.wait(0.05):
            try:
                conn.sendall(b"X")
            except OSError:
                return

    server = Server(trickle)
    try:
        with pytest.raises(FetchError, match="abgebrochen"):
            real(server, tmp_path, go=lambda: not stop.is_set(), every=0.05)
    finally:
        server.close()


def test_a_body_shorter_than_its_length_is_no_video(tmp_path: Path) -> None:
    def short(conn: Any, done: Any) -> None:
        head = b"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nContent-Length: 5000\r\n\r\n"
        conn.sendall(head + MP4)  # 76 bytes of 5000, then the connection closes

    server = Server(short)
    try:
        with pytest.raises(FetchError, match="unvollständig"):
            real(server, tmp_path)
    finally:
        server.close()
    assert list((tmp_path / "videos").iterdir()) == []


def test_a_close_answer_trickling_chunk_lines_is_still_stopped(tmp_path: Path) -> None:
    """Codex studio r3: with „Connection: close“ http.client drops conn.sock — the watch must still reach the
    socket the response reads from."""
    import time

    def chunks(conn: Any, done: Any) -> None:
        head = (
            b"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nTransfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
        )
        conn.sendall(head + b"%x\r\n" % len(MP4) + MP4 + b"\r\n")
        while not done.wait(0.05):  # the next chunk-size line never ends
            try:
                conn.sendall(b"0")
            except OSError:
                return

    server = Server(chunks)
    start = time.monotonic()
    try:
        with pytest.raises(FetchError, match="zu lange"):
            real(server, tmp_path, deadline_s=0.5, every=0.05)
    finally:
        server.close()
    assert time.monotonic() - start < 5 and list((tmp_path / "videos").iterdir()) == []


def test_an_end_that_comes_after_the_stop_is_never_kept(tmp_path: Path) -> None:
    """Codex studio r3: the check runs after every read, the last (empty) one included."""
    import threading

    stop = threading.Event()

    def late_end(conn: Any, done: Any) -> None:
        head = b"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nTransfer-Encoding: chunked\r\n\r\n"
        conn.sendall(head + b"%x\r\n" % len(MP4) + MP4 + b"\r\n")
        stop.set()  # Not-Aus while the last chunk is still due
        done.wait(0.3)
        try:
            conn.sendall(b"0\r\n\r\n")
        except OSError:
            pass

    server = Server(late_end)
    try:
        with pytest.raises(FetchError, match="abgebrochen"):
            real(server, tmp_path, go=lambda: not stop.is_set(), every=0.05)
    finally:
        server.close()
    assert list((tmp_path / "videos").iterdir()) == []


def test_an_abort_before_the_connection_is_ready_shuts_it_when_it_is(tmp_path: Path) -> None:
    """Codex studio r4: the watch fired while TCP/TLS was still being set up — the latch shuts the socket
    the moment it exists, so no trickled header can hold Ace afterwards."""
    from ace_desktop.studio_media import _Pinned

    server = Server(lambda conn, done: done.wait(5))
    try:
        conn = _Pinned("cdn.higgsfield.ai", "127.0.0.1", 2.0, port=server.port)
        conn.abort()  # before connect()
        with pytest.raises(OSError, match="abgebrochen"):
            conn.connect()
    finally:
        server.close()


def test_a_watch_that_fired_while_connecting_sends_no_request(tmp_path: Path) -> None:
    calls = [0]

    def late() -> float:
        calls[0] += 1
        return 0.0 if calls[0] == 1 else 10_000.0

    class SlowNet(Net):
        def connect(self, host: str, ip: str, timeout: float) -> Any:
            import time as t

            t.sleep(0.2)  # the watch (every 0.05 s) trips meanwhile
            return super().connect(host, ip, timeout)

    net = SlowNet({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): video()})
    with pytest.raises(FetchError, match="zu lange"):
        fetch_video(URL, tmp_path / "v", "AI-Video-1", resolve=net.resolve, connect=net.connect, clock=late,
                    every=0.05)  # fmt: skip


def test_a_stop_during_fsync_keeps_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex studio r4: the last check sits right before the rename."""
    import ace_desktop.studio_media as media

    stop = {"now": False}
    real_fsync = media.os.fsync

    def fsync(fd: int) -> None:
        real_fsync(fd)
        stop["now"] = True  # Not-Aus while the file is being flushed

    monkeypatch.setattr(media.os, "fsync", fsync)
    with pytest.raises(FetchError, match="abgebrochen"):
        fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): video()}), tmp_path, go=lambda: not stop["now"])
    assert list((tmp_path / "videos").iterdir()) == []


def test_a_malformed_redirect_is_a_fetch_error(tmp_path: Path) -> None:
    bad = Resp(302, headers={"Location": "https://["})
    with pytest.raises(FetchError):
        fetch(Net({("cdn.higgsfield.ai", "/v/abc.mp4?sig=1"): bad}), tmp_path)


def test_a_stalled_tls_handshake_is_cut_by_abort(tmp_path: Path) -> None:
    """Codex studio r5: the server takes the connection and never answers the TLS hello — abort() from the
    watch thread cuts the handshake long before the socket timeout."""
    import threading
    import time

    from ace_desktop.studio_media import _Pinned

    server = Server(lambda conn, done: done.wait(10))  # reads the ClientHello, answers nothing
    try:
        conn = _Pinned("cdn.higgsfield.ai", "127.0.0.1", 8.0, port=server.port)
        threading.Timer(0.3, conn.abort).start()
        start = time.monotonic()
        with pytest.raises(OSError):
            conn.connect()
        assert time.monotonic() - start < 4  # not the 8 s timeout
    finally:
        server.close()


def test_a_broken_http_answer_is_a_fetch_error(tmp_path: Path) -> None:
    def garbage(conn: Any, done: Any) -> None:
        conn.sendall(b"das ist kein HTTP\r\n\r\n")

    server = Server(garbage)
    try:
        with pytest.raises(FetchError, match="gestört"):
            real(server, tmp_path)
    finally:
        server.close()


def test_a_complete_answer_over_real_http_is_stored(tmp_path: Path) -> None:
    def full(conn: Any, done: Any) -> None:
        head = f"HTTP/1.1 200 OK\r\nContent-Type: video/mp4\r\nContent-Length: {len(MP4)}\r\n\r\n".encode()
        conn.sendall(head + MP4)

    server = Server(full)
    try:
        assert real(server, tmp_path).read_bytes() == MP4
    finally:
        server.close()
