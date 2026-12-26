"""Hardening of the official sources after the Codex review of 2026-09-29: no redirects, one absolute deadline
(also against a server that trickles bytes), linear HTML handling, malformed payloads as plain errors.

The download tests talk to a tiny local socket server over plain HTTP — the ``connect`` hook of ``download``
exists for exactly this; production always uses HTTPS."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from ace_core.official import (
    MAX_BYTES,
    SourceError,
    download,
    fed_number,
    fed_upper_bound,
    fetch_bls,
    html_text,
)
from ace_core.prices import binance_closes, parse_klines

#: requests the "count" server received, per port
REQUESTS: dict[int, int] = {}


@contextmanager
def server(behaviour: str) -> Iterator[int]:
    """A one-connection-at-a-time server on 127.0.0.1 with a fixed behaviour."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(5)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                try:
                    port = listener.getsockname()[1]
                    if behaviour == "accepts":
                        REQUESTS[port] = REQUESTS.get(port, 0) + 1
                        continue
                    if behaviour == "count":
                        conn.settimeout(3)
                        if conn.recv(65536):
                            REQUESTS[port] = REQUESTS.get(port, 0) + 1
                            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                        continue
                    conn.recv(65536)
                    if behaviour == "redirect":
                        conn.sendall(
                            b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/\r\n"
                            b"Content-Length: 0\r\n\r\n"
                        )
                    elif behaviour == "ok":
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhallo")
                    elif behaviour == "big":
                        size = MAX_BYTES + 10
                        conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {size}\r\n\r\n".encode())
                        conn.sendall(b"x" * size)
                    elif behaviour == "trickle_body":
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n")
                        while not stop.is_set():
                            conn.sendall(b"x")
                            time.sleep(0.05)
                    elif behaviour == "trickle_close":  # the response owns the socket
                        conn.sendall(
                            b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 100000\r\n\r\n"
                        )
                        while not stop.is_set():
                            conn.sendall(b"x")
                            time.sleep(0.05)
                    elif behaviour == "trickle_headers":
                        conn.sendall(b"HTTP/1.1 200 OK\r\n")
                        while not stop.is_set():
                            conn.sendall(b"X-A: b\r\n")
                            time.sleep(0.05)
                except OSError:
                    pass

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        stop.set()
        listener.close()


def local(port: int):  # noqa: ANN201
    return lambda _host, _port, timeout: http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)


def test_a_normal_answer_comes_through() -> None:
    with server("ok") as port:
        assert download("https://api.bls.gov/x", timeout_s=2, connect=local(port)) == b"hallo"


def test_redirects_are_never_followed() -> None:
    with server("redirect") as port, pytest.raises(SourceError, match="HTTP 302"):
        download("https://api.bls.gov/x", timeout_s=2, connect=local(port))


def test_too_big_is_refused() -> None:
    with server("big") as port, pytest.raises(SourceError, match="größer"):
        download("https://api.bls.gov/x", timeout_s=5, connect=local(port))


@pytest.mark.parametrize("behaviour", ["trickle_body", "trickle_headers"])
def test_a_trickling_server_cannot_hold_the_caller(behaviour: str) -> None:
    with server(behaviour) as port:
        started = time.monotonic()
        with pytest.raises(SourceError, match="zu langsam"):
            download("https://api.bls.gov/x", timeout_s=0.3, connect=local(port))
        assert time.monotonic() - started < 2.0  # 3 × 0.3 s plus a little


@pytest.mark.parametrize(
    "url", ["http://api.bls.gov/x", "ftp://api.bls.gov/x", "https://user:pw@api.bls.gov/x", "https:///x"]
)
def test_only_plain_https_urls(url: str) -> None:
    with pytest.raises(SourceError):
        download(url)


def test_html_text_is_linear_on_hostile_markup() -> None:
    for hostile in (
        "<" * MAX_BYTES,
        "<a" * (MAX_BYTES // 2),
        "<!--" * (MAX_BYTES // 4),
        "a<b>" * (MAX_BYTES // 4),
    ):
        started = time.monotonic()
        html_text(hostile)
        assert time.monotonic() - started < 2.0


def test_html_text_drops_scripts_styles_and_comments() -> None:
    fake = "target range for the federal funds rate at 0 to 1/4 percent"
    real = "target range for the federal funds rate at 3-3/4 to 4 percent"
    html = (
        f"<script>var s = '{fake}';</script><style>p{{}}</style><!-- {fake} -->"
        f"<p>The Committee decided to maintain the {real}.</p>< >"
    )
    assert "0 to 1/4" not in html_text(html)
    assert fed_upper_bound(html) is not None and fed_upper_bound(html).value == 4.0  # type: ignore[union-attr]


def test_zero_denominators_are_no_numbers() -> None:
    with pytest.raises(ValueError):
        fed_number("1/0")
    assert fed_upper_bound("target range for the federal funds rate at 1/0 to 2 percent") is None


def test_malformed_bls_shapes_are_errors_or_not_yet_never_crashes() -> None:
    at = datetime(2026, 9, 11, 12, 30, tzinfo=UTC)
    shapes = [
        {"status": "REQUEST_SUCCEEDED", "Results": {"series": [{"seriesID": "CUSR0000SA0", "data": 1}]}},
        {"status": "REQUEST_SUCCEEDED", "Results": []},
        {"status": "REQUEST_SUCCEEDED", "Results": {"series": [{"seriesID": 5}]}},
        {"status": ["x"], "message": "nope"},
        [1, 2],
    ]
    for shape in shapes:
        body = json.dumps(shape).encode()
        result = fetch_bls("bls_cpi", at, fetch=lambda *a, body=body, **k: body)
        assert result.status in ("error", "not_yet")
        assert result.values == {}


def test_absurd_candle_times_are_dropped() -> None:
    rows = [[60_000 * 10**12, "1", "1", "1", "5", "1"], [-60_000, "1", "1", "1", "5", "1"]]
    assert parse_klines(json.dumps(rows).encode()) == {}


# --- Codex review round 2: the worker really stops ------------------------------------------------------


def _download_threads() -> int:
    return sum(1 for t in threading.enumerate() if t.name == "ace-download" and t.is_alive())


def test_a_timed_out_worker_ends_also_when_the_response_owns_the_socket() -> None:
    before = _download_threads()
    with server("trickle_close") as port:
        with pytest.raises(SourceError, match="zu langsam"):
            download("https://api.bls.gov/x", timeout_s=0.3, connect=local(port))
        deadline = time.monotonic() + 2.0
        while _download_threads() > before and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _download_threads() == before  # the worker did not keep reading in the background


def test_deeply_nested_json_is_a_plain_error() -> None:
    at = datetime(2026, 9, 11, 12, 30, tzinfo=UTC)
    nested = b"[" * 200_000 + b"]" * 200_000
    assert fetch_bls("bls_cpi", at, fetch=lambda *a, **k: nested).status == "error"
    start = datetime(2026, 9, 11, 12, 28, tzinfo=UTC)
    assert binance_closes("BTC", start, start.replace(minute=40), fetch=lambda *a, **k: nested) is None


# --- Codex review round 3: name lookups and piled-up workers -------------------------------------------


def test_a_name_lookup_past_the_deadline_never_opens_a_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    import ace_core.official as official

    real = socket.getaddrinfo

    def slow(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        time.sleep(1.0)
        return real(*args, **kwargs)

    monkeypatch.setattr(official.socket, "getaddrinfo", slow)
    with server("accepts") as port:
        with pytest.raises(SourceError, match="zu langsam"):
            download("https://api.bls.gov/x", timeout_s=0.2, connect=local(port))
        time.sleep(1.5)  # the lookup finishes meanwhile …
        assert REQUESTS.get(port, 0) == 0  # … and no connection was opened at all


def test_when_all_download_slots_hang_new_requests_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    import ace_core.official as official

    monkeypatch.setattr(official, "_SLOTS", threading.BoundedSemaphore(1))
    assert official._SLOTS.acquire(blocking=False)  # noqa: SLF001 — one worker still hangs somewhere
    with pytest.raises(SourceError, match="zu viele"):
        download("https://api.bls.gov/x", timeout_s=0.2)
    official._SLOTS.release()  # noqa: SLF001
    with server("ok") as port:
        assert download("https://api.bls.gov/x", timeout_s=2, connect=local(port)) == b"hallo"


def test_a_failed_tls_handshake_closes_its_socket_at_once() -> None:
    import ssl

    class FakeTLS:
        def __init__(self, sock: socket.socket) -> None:
            self.sock, self.closed = sock, False

        def settimeout(self, _timeout: float) -> None:
            pass

        def do_handshake(self) -> None:
            raise ssl.SSLError("Zertifikat passt nicht")

        def close(self) -> None:
            self.closed = True
            self.sock.close()

    class Context:
        made: list[FakeTLS] = []

        def wrap_socket(self, sock: socket.socket, **_kwargs: object) -> FakeTLS:
            tls = FakeTLS(sock)
            Context.made.append(tls)
            return tls

    with server("ok") as port:
        connect = lambda _h, _p, timeout: http.client.HTTPSConnection(  # noqa: E731
            "127.0.0.1", port, timeout=timeout, context=Context()
        )
        with pytest.raises(SourceError):
            download("https://api.bls.gov/x", timeout_s=2, connect=connect)
    assert Context.made and all(tls.closed for tls in Context.made)
