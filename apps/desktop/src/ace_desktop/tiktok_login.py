"""``ace tiktok login`` — one-time consent so Ace may put drafts into Noah's TikTok inbox (PLAN §14).

Like ``youtube_login`` (its callback server is reused) with TikTok's rules (Login Kit for Desktop, checked
2026-11-04): the redirect URI is the one registered in Noah's app (``http://localhost:8793/callback``), PKCE
with a HEX-encoded SHA-256 challenge (not base64url), scopes comma-separated. Only the refresh token goes
to the vault (read back before it counts); ``social_platforms.TikTokTokens`` renews the 24-h access token.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import secrets
import threading
import urllib.parse
import webbrowser
from collections.abc import Callable

from ace_core.social_platforms import Request, TikTokTokens, channel_key, https_request

from . import keys
from .youtube_login import LoginError, _safe, _Server

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
PORT, PATH = 8793, "/callback"
REDIRECT_URI = f"http://localhost:{PORT}{PATH}"  # exactly as registered in the TikTok app (Desktop)
SCOPES = ("user.info.basic", "user.info.stats", "video.list", "video.upload")
REFRESH_KEY = "TIKTOK_REFRESH_TOKEN"
TIMEOUT_S = 300.0
_OPEN_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_FALLBACK = "Fehler bei der TikTok-Anmeldung. Ob ein Token gespeichert ist: `uv run ace keys status`."


def pkce_pair() -> tuple[str, str]:
    """(verifier, challenge): TikTok Desktop wants the SHA-256 of the verifier as HEX."""
    verifier = secrets.token_urlsafe(64)  # 86 unreserved characters (43–128 allowed)
    return verifier, hashlib.sha256(verifier.encode("ascii")).hexdigest()


def auth_url(client_key: str, state: str, challenge: str) -> str:
    query = urllib.parse.urlencode({
        "client_key": client_key, "scope": ",".join(SCOPES), "response_type": "code",
        "redirect_uri": REDIRECT_URI, "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256",
    })  # fmt: skip
    return f"{AUTH_URL}?{query}"


def login(
    *,
    keys_get: Callable[[str], str | None] = keys.get,
    store: Callable[[str, str], None] = keys.store,
    read_back: Callable[[str], str | None] = keys._keyring_get,  # noqa: SLF001
    open_browser: Callable[[str], bool] = webbrowser.open,
    request: Request = https_request,
    timeout_s: float = TIMEOUT_S,
    say: Callable[[str], None] = print,
    channel: str = "",
) -> int:
    """Exit code for the CLI. Nothing leaves here as an exception — a traceback could carry a secret.
    ``channel``: the social.yaml id of a further account, its token under its own key."""
    try:
        return _login(keys_get, store, read_back, open_browser, request, timeout_s, say, channel)
    except LoginError as exc:
        message = str(exc)
    except Exception:  # noqa: BLE001
        message = _FALLBACK
    with contextlib.suppress(Exception):
        say(_safe(message))
    return 1


def _login(
    keys_get: Callable[[str], str | None],
    store: Callable[[str, str], None],
    read_back: Callable[[str], str | None],
    open_browser: Callable[[str], bool],
    request: Request,
    timeout_s: float,
    say: Callable[[str], None],
    channel: str = "",
) -> int:
    if channel and not re.fullmatch(r"[a-z0-9_-]{2,32}", channel):
        raise LoginError("Kanal-Name: nur a–z, 0–9, - und _ (2–32 Zeichen), z. B. tt-clips.")
    token_key = channel_key(REFRESH_KEY, channel)
    client_key, client_secret = keys_get("TIKTOK_CLIENT_KEY"), keys_get("TIKTOK_CLIENT_SECRET")
    if not client_key or not client_secret:
        raise LoginError(
            "Es fehlt TIKTOK_CLIENT_KEY oder TIKTOK_CLIENT_SECRET (developers.tiktok.com → deine App „Ace“ → "
            "Sandbox → Credentials). In .env eintragen, dann `uv run ace keys import`."
        )
    state = secrets.token_urlsafe(32)
    verifier, challenge = pkce_pair()
    try:
        server = _Server(state, port=PORT, path=PATH, provider="TikTok")
    except OSError:
        raise LoginError(
            f"Port {PORT} ist belegt — läuft die Anmeldung schon in einem anderen Fenster?"
        ) from None
    worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    worker.start()
    try:
        if not open_browser(auth_url(client_key, state, challenge)):
            raise LoginError("Der Browser ließ sich nicht öffnen — Standardbrowser in Windows prüfen.")
        say(
            f"Browser geöffnet — bei TikTok anmelden und „Ace“ erlauben. Ich warte {timeout_s / 60:.0f} min …"
        )
        if not server.finished.wait(timeout_s):
            server.settle(
                failure="Keine Antwort von TikTok — abgebrochen, nichts gespeichert. Einfach nochmal."
            )
    finally:
        server.shutdown()
        server.server_close()
    if server.failure or not server.code:
        raise LoginError(server.failure or "Anmeldung abgebrochen — nichts gespeichert.")
    body = urllib.parse.urlencode({
        "client_key": client_key, "client_secret": client_secret, "code": server.code,
        "grant_type": "authorization_code", "redirect_uri": REDIRECT_URI, "code_verifier": verifier,
    }).encode("ascii")  # fmt: skip
    try:
        status, _h, raw = request(
            "POST", TikTokTokens.URL, body, {"Content-Type": "application/x-www-form-urlencoded"}, 20.0
        )
        data = json.loads(raw.decode("utf-8")) if status == 200 else {}
    except Exception:  # noqa: BLE001 — the answer could echo the code
        data = {}
    refresh, open_id = data.get("refresh_token"), data.get("open_id")
    if not isinstance(refresh, str) or not refresh or not isinstance(open_id, str) or not open_id:
        error = data.get("error") if isinstance(data.get("error"), str) else "keine Antwort"
        raise LoginError(f"TikTok hat den Code nicht angenommen ({error[:40]}) — nichts gespeichert.")
    with contextlib.suppress(Exception):  # the backend's error text could echo the value
        store(token_key, refresh)
    try:
        verified = read_back(token_key) == refresh
    except Exception:  # noqa: BLE001
        verified = False
    if not verified:
        raise LoginError(
            "Windows-Tresor: Token nicht bestätigt gespeichert. Einfach nochmal `uv run ace tiktok login`."
        )
    say("✓ TikTok verbunden — das Dauer-Token liegt im Windows-Tresor (nirgends angezeigt).")
    try:  # Codex 30.12: an old value in the environment or .env wins over the vault at runtime
        shadowed = keys_get(token_key) != refresh
    except Exception:  # noqa: BLE001
        shadowed = True
    if shadowed:
        say(
            "⚠️ Ace liest noch ein ALTES TikTok-Token (aus .env oder einer Umgebungsvariable) — dort "
            f"{token_key} löschen, sonst bleibt TikTok getrennt."
        )
    say(
        "In config/social.yaml unter channels: eintragen (Ace darf die Datei nicht ändern — das machst du):\n"
    )
    shown = open_id if _OPEN_ID.fullmatch(open_id) else "(unerwartete Form — bitte Claude fragen)"
    say(f"  {channel or 'tt-main'}:\n    platform: tiktok\n    label: \"TikTok\"\n    visibility: private\n"
        f"    account_id: {json.dumps(shown)}\n")  # fmt: skip
    return 0
