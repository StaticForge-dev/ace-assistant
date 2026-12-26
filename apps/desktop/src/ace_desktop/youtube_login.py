"""``ace youtube login`` — one-time Google consent that puts ``YOUTUBE_REFRESH_TOKEN`` into the vault.

OAuth 2.0 for installed apps (loopback redirect, RFC 8252) with PKCE S256 and a random ``state``, stdlib only:

* A small HTTP server on ``127.0.0.1`` (random free port, exclusive bind) takes exactly ONE callback with the
  matching ``state``. Requests without it (wrong/missing ``state``, ``/favicon.ico``) are refused and change
  nothing. Each request runs in its own daemon thread, so a slow or idle client can neither hold back the real
  callback nor the deadline: after ``TIMEOUT_S`` the login ends with a German message, whatever is still open.
* The code is exchanged at Google's token endpoint (same ``TOKEN_URL`` the YouTube adapter refreshes at).
  The refresh token goes ONLY to ``keys.store`` (Windows Credential Manager) and is read back to verify.
  Tokens and the code are never printed, logged, returned or put in an exception text; Google's error
  answers are reduced to their short error code, every message passes ``keys.redact``, and nothing escapes
  ``login`` as a traceback. The callback page drops ``code``/``state`` from the address bar at once.
* Afterwards ``channels.list?mine=true`` names the channel (title + ``UC…`` id) and prints the YAML snippet
  for ``config/social.yaml`` — a protected file Noah edits himself.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import http.client
import http.server
import json
import os
import re
import secrets
import socket
import ssl
import threading
import urllib.parse
import webbrowser
from collections.abc import Callable
from typing import Any

from ace_core.social import SocialError
from ace_core.social_platforms import Request, YouTube, channel_key, https_request

from . import keys

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = YouTube.TOKEN_URL
SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
)
TIMEOUT_S = 300.0
REFRESH_KEY = "YOUTUBE_REFRESH_TOKEN"
_CHANNEL_NAME = re.compile(r"[a-z0-9_-]{2,32}")  # the channel ids social.yaml accepts
_CHANNEL_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
_ERROR_CODE = re.compile(r"[a-z_]{1,40}")
_PAGE_DONE = (
    "Antwort erhalten — ob alles geklappt hat, steht im Terminal. Du kannst dieses Fenster schließen."
)
_PAGE_REFUSED = "Diese Adresse gehört zu keiner laufenden Anmeldung."
_FALLBACK = "Fehler bei der YouTube-Anmeldung. Ob ein Token gespeichert ist: `uv run ace keys status`."


class LoginError(Exception):
    """A German message that is safe to print (never contains a token, code or key)."""


def pkce_pair() -> tuple[str, str]:
    """(verifier, S256 challenge) — RFC 7636, 43+ chars from the unreserved alphabet."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def auth_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{AUTH_URL}?{query}"


class _Server(http.server.ThreadingHTTPServer):
    # Windows: SO_REUSEADDR would let another process bind the same port and take the callback
    allow_reuse_address = False
    daemon_threads = True  # a dripping client never keeps the process (or server_close) waiting

    def __init__(self, state: str, *, port: int = 0, path: str = "/", provider: str = "Google") -> None:
        """``port`` 0 = any free one (Google); TikTok needs the registered fixed port + path."""
        self.state, self.path, self.provider = state, path, provider
        self.code: str | None = None
        self.failure: str | None = None
        self.finished = threading.Event()
        self._settle_lock = threading.Lock()
        super().__init__(("127.0.0.1", port), _Handler)

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):  # Windows only
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def settle(self, *, code: str | None = None, failure: str | None = None) -> bool:
        """The first outcome wins (callback or timeout); False if one was already there."""
        with self._settle_lock:
            if self.finished.is_set():
                return False
            self.code, self.failure = code, failure
            self.finished.set()
            return True

    def handle_error(self, request: Any, client_address: Any) -> None:
        pass  # the default prints a traceback that could hold the request line (with the code)


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Server
    timeout = 10  # an idle connection only ties up its own daemon thread, and only this long

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 — stdlib signature
        pass  # the default logs the request line — which carries the authorization code

    def do_GET(self) -> None:  # noqa: N802 — stdlib name
        parts = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parts.query)
        state = (query.get("state") or [""])[0]
        matches = hmac.compare_digest(state.encode("utf-8"), self.server.state.encode("utf-8"))
        if parts.path != self.server.path or not matches:  # unknown requests change nothing (state)
            self._page(404 if parts.path != self.server.path else 400, _PAGE_REFUSED)
            return
        error = (query.get("error") or [""])[0]
        code = (query.get("code") or [""])[0]
        if error or not code:
            reason = error if _ERROR_CODE.fullmatch(error) else "ohne Code"
            if reason == "access_denied":
                failure = f"Du hast die Zustimmung bei {self.server.provider} abgelehnt — nichts gespeichert."
            else:
                failure = (
                    f"{self.server.provider} hat die Anmeldung abgebrochen ({reason}) — nichts gespeichert."
                )
            settled = self.server.settle(failure=failure)
        else:
            settled = self.server.settle(code=code)
        self._page(200 if settled else 409, _PAGE_DONE if settled else _PAGE_REFUSED)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # the stdlib page echoes parts of a malformed request (which may hold the code) and lacks our headers
        self.close_connection = True
        self._page(code if 400 <= code < 600 else 400, _PAGE_REFUSED)

    def _page(self, status: int, text: str) -> None:
        body = (
            '<!doctype html><meta charset="utf-8"><title>Ace</title>'
            '<script>history.replaceState(null, "", "/")</script>'  # code + state out of the address bar
            f'<p style="font:18px system-ui;margin:3em">{text}</p>'
        ).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)


def _google_error(raw: bytes) -> str:
    """Only Google's short error code (``invalid_grant`` …) — never the rest of the answer."""
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "unlesbar"
    error = data.get("error") if isinstance(data, dict) else None
    return error if isinstance(error, str) and _ERROR_CODE.fullmatch(error) else "unbekannt"


def _exchange(
    code: str, verifier: str, redirect_uri: str, client_id: str, client_secret: str, request: Request
) -> tuple[str, str]:
    """(refresh token, access token) — both only kept in local variables by the caller."""
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "client_secret": client_secret,
        }
    ).encode("ascii")
    try:
        status, _h, raw = request(
            "POST", TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"}, 20.0
        )
    except (SocialError, TimeoutError, OSError, ssl.SSLError, http.client.HTTPException):
        raise LoginError("Google-Anmeldung nicht erreichbar — Internet prüfen und nochmal.") from None
    if status != 200:
        raise LoginError(
            f"Google hat den Code nicht angenommen ({status}, {_google_error(raw)}) — nichts gespeichert."
        )
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise LoginError("Antwort von Google unlesbar — nichts gespeichert.") from None
    if not isinstance(data, dict):
        raise LoginError("Antwort von Google unlesbar — nichts gespeichert.")
    granted = set(str(data.get("scope") or "").split())
    missing = [scope.rsplit("/", 1)[-1] for scope in SCOPES if scope not in granted]
    if missing:
        raise LoginError(
            f"Nicht alle Häkchen gesetzt (fehlt: {', '.join(missing)}) — nichts gespeichert. "
            "Nochmal und ALLE Häkchen setzen."
        )
    refresh, access = data.get("refresh_token"), data.get("access_token")
    if not isinstance(refresh, str) or not refresh:
        raise LoginError(
            "Google gab kein Dauer-Token zurück — unter myaccount.google.com/permissions „Ace“ entfernen "
            "und nochmal."
        )
    if not isinstance(access, str) or not access:
        raise LoginError("Google-Antwort ohne Zugangs-Token — nichts gespeichert.")
    return refresh, access


def _channels(access: str, request: Request) -> list[tuple[str, str]]:
    """(channel id, title) of the logged-in account; an empty list if it cannot be read — never raises."""
    try:
        status, _h, raw = request(
            "GET",
            f"{YouTube.API}/channels?part=snippet&mine=true",
            None,
            {"Authorization": f"Bearer {access}"},
            20.0,
        )
        if status != 200:
            return []
        data = json.loads(raw.decode("utf-8"))
        items = data.get("items") if isinstance(data, dict) else None
        found = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            cid, snippet = item.get("id"), item.get("snippet")
            if not isinstance(cid, str) or not _CHANNEL_ID.fullmatch(cid):
                continue
            title = snippet.get("title") if isinstance(snippet, dict) else None
            title = "".join(ch for ch in title if ch.isprintable())[:60] if isinstance(title, str) else ""
            found.append((cid, title or cid))
        return found
    except Exception:
        return []


def yaml_snippet(channel_id: str, title: str, name: str = "yt-main") -> str:
    label = json.dumps(title, ensure_ascii=False)  # a JSON string is a valid double-quoted YAML scalar
    return (
        "enabled: true\n"
        "channels:\n"
        f"  {name}:\n"
        "    platform: youtube\n"
        f"    label: {label}\n"
        "    visibility: private\n"
        f"    account_id: {channel_id}\n"
    )


def _shadowed(name: str = REFRESH_KEY) -> list[str]:
    """Places that still hold the refresh token and would win over the vault (keys.get order)."""
    places = []
    if os.environ.get(name):
        places.append("Umgebungsvariable")
    if keys._dotenv().get(name):  # noqa: SLF001 — names only, the value is never read out
        places.append(".env")
    return places


def _safe(text: str) -> str:
    try:
        return keys.redact(text)
    except Exception:  # noqa: BLE001 — redaction failed: show nothing dynamic
        return _FALLBACK


def login(
    *,
    keys_get: Callable[[str], str | None] = keys.get,
    store: Callable[[str, str], None] = keys.store,
    read_back: Callable[[str], str | None] = keys._keyring_get,  # noqa: SLF001
    open_browser: Callable[[str], bool] = webbrowser.open,
    request: Request = https_request,
    timeout_s: float = TIMEOUT_S,
    shadowed: Callable[[str], list[str]] = _shadowed,
    say: Callable[[str], None] = print,
    channel: str = "",
) -> int:
    """Exit code for the CLI. Nothing leaves here as an exception — a traceback could carry a secret.
    ``channel``: the social.yaml id of a further account, its token under its own key."""
    try:
        return _login(keys_get, store, read_back, open_browser, request, timeout_s, shadowed, say, channel)
    except LoginError as exc:
        message = str(exc)
    except Exception:  # noqa: BLE001
        message = _FALLBACK
    with contextlib.suppress(Exception):  # a broken output must not turn into a traceback either
        say(_safe(message))
    return 1


def _login(
    keys_get: Callable[[str], str | None],
    store: Callable[[str, str], None],
    read_back: Callable[[str], str | None],
    open_browser: Callable[[str], bool],
    request: Request,
    timeout_s: float,
    shadowed: Callable[[str], list[str]],
    say: Callable[[str], None],
    channel: str = "",
) -> int:
    if channel and not _CHANNEL_NAME.fullmatch(channel):
        raise LoginError("Kanal-Name: nur a–z, 0–9, - und _ (2–32 Zeichen), z. B. yt-clips.")
    token_key = channel_key(REFRESH_KEY, channel)
    client_id, client_secret = keys_get("YOUTUBE_CLIENT_ID"), keys_get("YOUTUBE_CLIENT_SECRET")
    if not client_id or not client_secret:
        lacking = [
            n
            for n, v in (("YOUTUBE_CLIENT_ID", client_id), ("YOUTUBE_CLIENT_SECRET", client_secret))
            if not v
        ]
        raise LoginError(
            f"Es fehlt: {', '.join(lacking)}. Erst in der Google Cloud Console eine OAuth-Client-ID "
            "(Typ Desktop-App) anlegen, in .env eintragen und `uv run ace keys import` "
            "(Anleitung: docs/ANLEITUNG-NOAH.md, 3b)."
        )
    code, verifier, redirect_uri = _consent(client_id, open_browser, timeout_s, say)
    refresh, access = _exchange(code, verifier, redirect_uri, client_id, client_secret, request)
    # only the read-back decides: a backend may fail after writing, or "succeed" without keeping it
    with contextlib.suppress(Exception):  # the backend's error text could echo the value
        store(token_key, refresh)
    try:
        verified = read_back(token_key) == refresh
    except Exception:  # noqa: BLE001
        verified = False
    if not verified:
        raise LoginError(
            "Windows-Tresor: Token nicht bestätigt gespeichert (Gegenprobe fehlgeschlagen). "
            "Einfach nochmal `uv run ace youtube login`."
        )
    say("✓ YouTube verbunden — das Dauer-Token liegt im Windows-Tresor (nicht in .env, nirgends angezeigt).")
    try:
        places = shadowed(token_key)
    except Exception:  # noqa: BLE001
        places = []
    for place in places:
        say(
            f"ACHTUNG: {token_key} steht auch in {place} und hat dort Vorrang — die Zeile dort löschen "
            "(nicht importieren, sonst wäre das alte Token wieder aktiv)."
        )
    found = _channels(access, request)
    if not found:
        say(
            "Kanal konnte nicht gelesen werden. Kanal-ID selbst holen: youtube.com/account_advanced "
            "(beginnt mit UC…) und in config/social.yaml als account_id eintragen."
        )
        return 0
    cid, title = found[0]
    say(_safe(f"Kanal: {title}  ·  ID: {cid}"))
    say("In config/social.yaml eintragen (Ace darf die Datei nicht ändern — das machst du):\n")
    say(_safe(yaml_snippet(cid, title, channel or "yt-main")))
    return 0


def _consent(
    client_id: str, open_browser: Callable[[str], bool], timeout_s: float, say: Callable[[str], None]
) -> tuple[str, str, str]:
    """(code, PKCE verifier, redirect uri) once Google sends Noah back with the matching state."""
    state = secrets.token_urlsafe(32)
    verifier, challenge = pkce_pair()
    server = _Server(state)
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    worker.start()
    try:
        redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
        if not open_browser(auth_url(client_id, redirect_uri, state, challenge)):
            raise LoginError("Der Browser ließ sich nicht öffnen — Standardbrowser in Windows prüfen.")
        minutes = f"{timeout_s / 60:.0f} min"
        say(f"Browser geöffnet — bei Google anmelden und zustimmen (alle Häkchen). Ich warte {minutes} …")
        timeout = (
            "Keine Antwort von Google in " + minutes + " — abgebrochen, nichts gespeichert. Einfach nochmal."
        )
        if not server.finished.wait(timeout_s):
            server.settle(failure=timeout)  # loses only to a callback that arrived this very moment
    finally:
        server.shutdown()  # stops accepting; open slow connections are daemon threads and die with us
        server.server_close()
    if server.failure or not server.code:
        raise LoginError(server.failure or "Anmeldung abgebrochen — nichts gespeichert.")
    return server.code, verifier, redirect_uri
