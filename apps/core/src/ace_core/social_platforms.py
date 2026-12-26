"""The platforms behind ``ace_core.social`` (M6d, PLAN §14 "Social-Realität").

* **YouTube** (Data API v3): resumable upload, privacy from ``config/social.yaml`` (``private`` until the
  Google audit). The post's marker goes into the video's tags (not shown publicly), so an unclear upload is
  found again in the channel's uploads instead of being uploaded twice. Keys: ``YOUTUBE_CLIENT_ID``,
  ``YOUTUBE_CLIENT_SECRET``, ``YOUTUBE_REFRESH_TOKEN`` (one-time consent in the browser).
* **TikTok** (Content Posting API): **only a draft** in Noah's TikTok inbox ("upload_draft") — he publishes
  himself. Keys: ``TIKTOK_ACCESS_TOKEN``. A lost answer cannot be looked up (drafts are not listed) → Noah.
* **Instagram** Reels need a publicly reachable video URL (Graph API pulls the file) — that is the core on
  the VPS (M5d). Until then honestly "nicht verbunden".

All HTTPS with certificate check (Mozilla CA list), no redirects followed, tokens only in headers, never
logged.
"""

from __future__ import annotations

import http.client
import json
import re
import ssl
import threading
import urllib.parse
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import certifi
from ace_kernel.clock import Clock, system_clock

from .social import Channel, Post, SocialError, SocialNotStarted, SocialRejected, SocialTransient

#: (method, url, body | file path, headers, timeout) -> (status, headers, body)
Request = Callable[[str, str, bytes | Path | None, dict[str, str], float], tuple[int, dict[str, str], bytes]]
MAX_ANSWER = 2_000_000


def channel_key(base: str, channel_id: str) -> str:
    """The secret of ONE account: ``YOUTUBE_REFRESH_TOKEN``
    + channel ``yt-clips`` → ``YOUTUBE_REFRESH_TOKEN__YT_CLIPS``. Without its own key a channel uses the plain
    one — safe, because every upload/lookup first checks the logged-in account against ``account_id``."""
    return f"{base}__{re.sub(r'[^A-Z0-9]', '_', channel_id.upper())}" if channel_id else base


QUOTA_LIMITS = {"insert": 100, "search": 100, "units": 10_000}
QUOTA_SHARE = 0.5
PACIFIC = ZoneInfo("America/Los_Angeles")
_DATA_API = "/youtube/v3/"
_UPLOAD_API = "/upload/youtube/v3/videos"


def youtube_cost(method: str, url: str) -> tuple[str, int] | None:
    """(bucket, units) of one request; None = not the Data API (login, Analytics) or the bytes of an upload
    whose session was already paid. Lists cost 1; writes we do not use yet are charged 50 (Google's price
    for most writes) — captions.list/insert would be more, add them here before using them."""
    parts = urllib.parse.urlsplit(url)
    if parts.hostname != "www.googleapis.com":
        return None
    if parts.path == _UPLOAD_API:
        return ("insert", 1) if method == "POST" else None
    if not parts.path.startswith(_DATA_API):
        return None
    if parts.path[len(_DATA_API) :] == "search":
        return ("search", 1)
    return ("units", 1 if method == "GET" else 50)


class YouTubeQuota:
    """Ace's own count per Pacific day (this device's database). Charged BEFORE the request goes out; when
    Ace's share is used up nothing is sent (``SocialNotStarted``: the post waits for the next round)."""

    def __init__(self, db: Any, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(
            "CREATE TABLE IF NOT EXISTS youtube_quota (day TEXT NOT NULL, bucket TEXT NOT NULL,"
            " used INTEGER NOT NULL, PRIMARY KEY (day, bucket));"
        )

    def _day(self) -> str:
        return self._clock().astimezone(PACIFIC).date().isoformat()

    @staticmethod
    def limit(bucket: str) -> int:
        return int(QUOTA_LIMITS[bucket] * QUOTA_SHARE)

    def charge(self, method: str, url: str) -> None:
        cost = youtube_cost(method, url)
        if cost is None:
            return
        bucket, units = cost
        day = self._day()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT used FROM youtube_quota WHERE day=? AND bucket=?", (day, bucket)
            ).fetchone()
            used = row[0] if row else 0
            if used + units > self.limit(bucket):
                raise SocialNotStarted(
                    "Aces YouTube-Tageskontingent ist aufgebraucht — nach Mitternacht US-Westküste "
                    "(meist 9 Uhr) geht es weiter."
                )
            conn.execute(
                "INSERT INTO youtube_quota (day, bucket, used) VALUES (?,?,?)"
                " ON CONFLICT(day, bucket) DO UPDATE SET used = used + excluded.used",
                (day, bucket, units),
            )

    def used_today(self) -> dict[str, int]:
        rows = self._db.query("SELECT bucket, used FROM youtube_quota WHERE day=?", (self._day(),))
        return {bucket: 0 for bucket in QUOTA_LIMITS} | {row[0]: row[1] for row in rows}


def https_request(
    method: str, url: str, body: bytes | Path | None, headers: dict[str, str], timeout: float
) -> tuple[int, dict[str, str], bytes]:
    """One HTTPS request; a Path body is streamed from disk. No redirects (http.client never follows)."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise SocialRejected("nur https")
    context = ssl.create_default_context(cafile=certifi.where())
    conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout, context=context)
    path = parts.path + (f"?{parts.query}" if parts.query else "")
    try:
        if isinstance(body, Path):
            with body.open("rb") as handle:
                conn.request(
                    method, path, body=handle, headers=headers | {"Content-Length": str(body.stat().st_size)}
                )
                response = conn.getresponse()
        else:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
        data = response.read(MAX_ANSWER + 1)[:MAX_ANSWER]
        return response.status, {k.lower(): v for k, v in response.getheaders()}, data
    finally:
        conn.close()


MB = 1024 * 1024
MIME = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}


def mime_of(video: Path) -> str:
    try:
        return MIME[video.suffix.lower()]
    except KeyError:
        raise SocialRejected(f"Dateityp {video.suffix} wird nicht hochgeladen.") from None


def chunk_layout(size: int) -> tuple[int, int]:
    """TikTok's rules: up to 64 MB in one piece; above that 10 MB chunks, the last one takes the rest."""
    if size <= 0:
        raise SocialRejected("Leere Videodatei.")
    if size <= 64 * MB:
        return size, 1
    chunk = 10 * MB
    return chunk, size // chunk


def _json(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise SocialTransient("Antwort unlesbar.") from None
    return data if isinstance(data, dict) else {}


def _check(status: int, what: str) -> None:
    if status in (400, 401, 403, 404, 413, 415):
        raise SocialRejected(f"{what}: abgelehnt ({status}).")
    if status == 429 or status >= 500:
        raise SocialTransient(f"{what}: gerade nicht erreichbar ({status}).")
    if not 200 <= status < 300:
        raise SocialTransient(f"{what}: unerwartete Antwort ({status}).")


REFRESH = "YOUTUBE_REFRESH_TOKEN"


class YouTube:
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    API = "https://www.googleapis.com/youtube/v3"
    UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"

    def __init__(
        self,
        keys_get: Callable[[str], str | None],
        *,
        request: Request = https_request,
        clock: Clock = system_clock,
        quota: YouTubeQuota | None = None,
    ) -> None:
        self._keys = keys_get
        self.quota = quota
        self._request = request
        if quota is not None:  # every Data API call — also performance.py's — is counted before it goes out
            send = request

            def counted(
                method: str, url: str, body: bytes | Path | None, headers: dict[str, str], timeout: float
            ) -> tuple[int, dict[str, str], bytes]:
                quota.charge(method, url)
                return send(method, url, body, headers, timeout)

            self._request = counted
        self._clock = clock
        self._lock = threading.Lock()
        self._tokens: dict[str, tuple[str, datetime]] = {}  # refresh token → (access token, valid until)

    def _refresh(self, channel_id: str = "") -> str:
        return self._keys(channel_key(REFRESH, channel_id)) or self._keys(REFRESH) or ""

    def connected(self, channel_id: str = "") -> bool:
        return bool(
            self._keys("YOUTUBE_CLIENT_ID")
            and self._keys("YOUTUBE_CLIENT_SECRET")
            and self._refresh(channel_id)
        )

    def _access(self, channel_id: str = "") -> str:
        with self._lock:
            now = self._clock()
            refresh = self._refresh(channel_id)
            cached = self._tokens.get(refresh)
            if cached and now < cached[1] - timedelta(minutes=5):
                return cached[0]
            body = urllib.parse.urlencode(
                {
                    "grant_type": "refresh_token",
                    "client_id": self._keys("YOUTUBE_CLIENT_ID") or "",
                    "client_secret": self._keys("YOUTUBE_CLIENT_SECRET") or "",
                    "refresh_token": refresh,
                }
            ).encode("ascii")
            try:
                status, _h, raw = self._request(
                    "POST", self.TOKEN_URL, body, {"Content-Type": "application/x-www-form-urlencoded"}, 20.0
                )
            except SocialError:
                raise
            except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException):
                raise SocialTransient("Google-Anmeldung nicht erreichbar.") from None
            _check(status, "Google-Anmeldung")
            data = _json(raw)
            token, lifetime = data.get("access_token"), data.get("expires_in", 3599)
            if not isinstance(token, str) or not token or not isinstance(lifetime, int):
                raise SocialTransient("Google-Anmeldung ohne Token.")
            self._tokens[refresh] = (token, now + timedelta(seconds=lifetime))
            return token

    def _auth(self, channel_id: str = "") -> dict[str, str]:
        return {"Authorization": f"Bearer {self._access(channel_id)}"}

    def upload(self, post: Post, video: Path, channel: Channel, allowed: Callable[[], bool]) -> str:
        try:
            # login first: if this fails nothing reached YouTube yet. ONE token for the whole upload (Codex
            # r1): the account check below holds for exactly the token every later request carries
            auth = self._auth(channel.id)
            status, _h, raw = self._request("GET", f"{self.API}/channels?part=id&mine=true", None, auth, 20.0)
            _check(status, "YouTube-Kanal")
            mine = [str(i.get("id")) for i in (_json(raw).get("items") or [])]
        except (SocialError, TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
            # login/account check failed (also an unreadable answer): nothing was sent yet → next round
            raise SocialNotStarted(f"Anmeldung/Konto-Prüfung: {type(exc).__name__}") from None
        if channel.account_id not in mine:  # the login belongs to another channel → never post there
            raise SocialRejected("Die YouTube-Anmeldung gehört nicht zum erlaubten Kanal.")
        meta = {
            "snippet": {
                "title": post.title,
                "description": post.caption,
                "tags": [post.marker],
                "categoryId": "22",
            },
            "status": {"privacyStatus": channel.visibility, "selfDeclaredMadeForKids": False},
        }
        headers = auth | {
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_of(video),
            "X-Upload-Content-Length": str(video.stat().st_size),
        }
        if not allowed():
            raise SocialNotStarted("Not-Aus")
        status, answer, _raw = self._request(
            "POST", self.UPLOAD, json.dumps(meta).encode("utf-8"), headers, 30.0
        )
        _check(status, "YouTube-Upload starten")  # nothing uploaded yet: a refusal here is a clean "no"
        session = answer.get("location", "")
        if not session.startswith("https://www.googleapis.com/upload/youtube/v3/videos"):
            raise SocialRejected("YouTube gab keine gültige Upload-Adresse zurück.")
        if not allowed():  # an opened session without bytes is no video
            raise SocialNotStarted("Not-Aus")
        status, _h, raw = self._request(
            "PUT", session, video, auth | {"Content-Type": mime_of(video)}, 3600.0
        )
        _check(status, "YouTube-Upload")
        video_id = _json(raw).get("id")
        if not isinstance(video_id, str) or not video_id:
            raise SocialTransient("YouTube-Upload ohne Video-ID.")
        return video_id

    #: pages of 50 uploads ``find`` looks through (2 quota units each) before it says „unknown“
    FIND_PAGES = 6

    def find(self, post: Post, channel: Channel) -> str | None:
        """The channel's uploads, newest first, looked through for this post's marker tag."""
        try:
            auth = self._auth(channel.id)  # one token for the whole lookup (the id check below holds for it)
            status, _h, raw = self._request(
                "GET", f"{self.API}/channels?part=contentDetails&mine=true", None, auth, 20.0
            )
            _check(status, "YouTube-Kanal")
            items = _json(raw).get("items") or []
            if not items or not isinstance(items[0], dict):  # Codex 30.13: a login without a channel
                raise SocialTransient("Diese Google-Anmeldung hat keinen YouTube-Kanal.")
            if str(items[0].get("id")) != channel.account_id:  # another account's uploads: never "not there"
                raise SocialTransient("Die YouTube-Anmeldung gehört nicht zu diesem Kanal.")
            uploads = ((items[0].get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
            if not uploads:
                return None
            page = ""
            for _ in range(self.FIND_PAGES):  # Codex 41.13: not only the newest 50 uploads
                params = {"part": "contentDetails", "playlistId": uploads, "maxResults": 50}
                query = urllib.parse.urlencode(params | ({"pageToken": page} if page else {}))
                status, _h, raw = self._request("GET", f"{self.API}/playlistItems?{query}", None, auth, 20.0)
                _check(status, "YouTube-Uploads")
                listing = _json(raw)
                ids = [(i.get("contentDetails") or {}).get("videoId") for i in (listing.get("items") or [])]
                ids = [i for i in ids if isinstance(i, str)]
                if ids:
                    query = urllib.parse.urlencode({"part": "snippet", "id": ",".join(ids)})
                    status, _h, raw = self._request("GET", f"{self.API}/videos?{query}", None, auth, 20.0)
                    _check(status, "YouTube-Videos")
                    for item in _json(raw).get("items") or []:
                        if post.marker in ((item.get("snippet") or {}).get("tags") or []):
                            return str(item.get("id"))
                page = str(listing.get("nextPageToken") or "")
                if not page:
                    return None  # the whole upload list looked through: really not there
        except SocialRejected as exc:
            raise SocialTransient(str(exc)) from None  # cannot look → still unknown, never "not there"
        except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException):
            raise SocialTransient("YouTube nicht erreichbar.") from None
        # more uploads than looked through: unknown, never "not there" (it would count as failed)
        raise SocialTransient("YouTube-Uploads nicht vollständig durchsucht.")


class TikTokTokens:
    """A fresh TikTok access token (it lives 24 h) from the refresh token that ``ace tiktok login`` stored.
    ``get`` stands in for ``keys.get``: only ``TIKTOK_ACCESS_TOKEN`` is resolved here. TikTok may hand out a
    NEW refresh token on every renewal: it is stored at once (``store``), so ONE instance must serve every
    TikTok user in a process (drafts + stats), never two racing with the same old token. Without login
    keys the old fixed ``TIKTOK_ACCESS_TOKEN`` stays as it was; a failed renewal reads as „not connected“."""

    URL = "https://open.tiktokapis.com/v2/oauth/token/"
    NEEDED = ("TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "TIKTOK_REFRESH_TOKEN")

    def __init__(
        self,
        keys_get: Callable[[str], str | None],
        store: Callable[[str, str], None] | None = None,
        *,
        request: Request = https_request,
        clock: Clock = system_clock,
    ) -> None:
        self._keys, self._store, self._request, self._clock = keys_get, store, request, clock
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[str, str, datetime]] = {}

    def get(self, name: str) -> str | None:
        """``TIKTOK_ACCESS_TOKEN`` (Noah's first account) or ``channel_key(TIKTOK_ACCESS_TOKEN, id)`` — the
        latter only from that channel's own refresh token
        (None without it: the caller takes the plain one)."""
        base = "TIKTOK_ACCESS_TOKEN"
        if name != base and not name.startswith(base + "__"):
            return self._keys(name)
        refresh_key = "TIKTOK_REFRESH_TOKEN" + name[len(base) :]
        if not (
            self._keys("TIKTOK_CLIENT_KEY") and self._keys("TIKTOK_CLIENT_SECRET") and self._keys(refresh_key)
        ):
            return self._keys(name)
        try:
            return self._access(refresh_key)
        except SocialError:
            return None  # TikTok down or the login expired: „nicht verbunden“, never a stale token

    def lease(self, channel_id: str) -> tuple[str, datetime] | None:
        """(access token, valid until) for a channel, renewed here if due — what the PC hands the core
        (``server_posts.TOKEN``): its own login, else the plain one exactly as ``TikTokDraft`` falls back.
        None for a fixed token without known expiry or a failed renewal."""
        own = self._keys(channel_key("TIKTOK_REFRESH_TOKEN", channel_id))
        name = channel_key("TIKTOK_ACCESS_TOKEN", channel_id) if own else "TIKTOK_ACCESS_TOKEN"
        token = self.get(name)
        cached = self._cache.get("TIKTOK_REFRESH_TOKEN" + name[len("TIKTOK_ACCESS_TOKEN") :])
        if not token or cached is None or cached[0] != token:
            return None
        return token, cached[2]

    def _access(self, refresh_key: str = "TIKTOK_REFRESH_TOKEN") -> str:
        with self._lock:
            now = self._clock()
            current = self._keys(refresh_key)  # a new login (another account?) drops the cache
            cached = self._cache.get(refresh_key)
            if cached and cached[1] == current and now < cached[2] - timedelta(minutes=10):
                return cached[0]
            body = urllib.parse.urlencode({
                "client_key": self._keys("TIKTOK_CLIENT_KEY") or "",
                "client_secret": self._keys("TIKTOK_CLIENT_SECRET") or "",
                "grant_type": "refresh_token",
                "refresh_token": current or "",
            }).encode("ascii")  # fmt: skip
            try:
                status, _h, raw = self._request(
                    "POST", self.URL, body, {"Content-Type": "application/x-www-form-urlencoded"}, 20.0
                )
            except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException):
                raise SocialTransient("TikTok-Anmeldung nicht erreichbar.") from None
            if self._keys(refresh_key) != current:  # a login stored a new one meanwhile (Codex)
                # shortcut: check-then-store, not atomic — a login in the same millisecond still races; rare
                raise SocialTransient("Neue TikTok-Anmeldung während der Erneuerung — nächster Versuch.")
            _check(status, "TikTok-Anmeldung")
            data = _json(raw)
            token, lifetime, refresh = (
                data.get("access_token"),
                data.get("expires_in"),
                data.get("refresh_token"),
            )
            if not isinstance(token, str) or not token or not isinstance(lifetime, int):
                raise SocialTransient("TikTok-Anmeldung ohne Token.")
            if isinstance(refresh, str) and refresh and refresh != current:
                if self._store is None:
                    raise SocialTransient(
                        "TikTok hat das Dauer-Token erneuert, hier kann es nicht gespeichert werden."
                    )
                try:
                    self._store(refresh_key, refresh)
                    kept = self._keys(refresh_key) == refresh
                except Exception:  # noqa: BLE001 — the backend's text could echo the token
                    kept = False
                if not kept:
                    raise SocialTransient(
                        "Neues TikTok-Dauer-Token nicht gespeichert — bitte `ace tiktok login`."
                    )
            # the identity of THIS answer (Codex): the rotated token we stored, else the one we sent
            owner = refresh if isinstance(refresh, str) and refresh and refresh != current else current
            self._cache[refresh_key] = (token, owner or "", now + timedelta(seconds=lifetime))
            return token


class TikTokDraft:
    """Only drafts (PLAN §14): the video lands in Noah's TikTok inbox, he posts it himself."""

    INIT = "https://open.tiktokapis.com/v2/post/publish/inbox/video/init/"
    USER = "https://open.tiktokapis.com/v2/user/info/?fields=open_id"

    def __init__(self, keys_get: Callable[[str], str | None], *, request: Request = https_request) -> None:
        self._keys = keys_get
        self._request = request

    def _token(self, channel_id: str = "") -> str:
        return (
            self._keys(channel_key("TIKTOK_ACCESS_TOKEN", channel_id))
            or self._keys("TIKTOK_ACCESS_TOKEN")
            or ""
        )

    def connected(self, channel_id: str = "") -> bool:
        return bool(self._token(channel_id))

    def upload(self, post: Post, video: Path, channel: Channel, allowed: Callable[[], bool]) -> str:
        token = self._token(channel.id)
        try:
            status, _h, raw = self._request(
                "GET", self.USER, None, {"Authorization": f"Bearer {token}"}, 20.0
            )
            _check(status, "TikTok-Konto")
            open_id = ((_json(raw).get("data") or {}).get("user") or {}).get("open_id")
        except (SocialError, TimeoutError, OSError, ssl.SSLError, http.client.HTTPException) as exc:
            # login/account check failed (also an unreadable answer): nothing was sent yet → next round
            raise SocialNotStarted(f"Anmeldung/Konto-Prüfung: {type(exc).__name__}") from None
        if open_id != channel.account_id:
            raise SocialRejected("Der TikTok-Zugang gehört nicht zum erlaubten Konto.")
        size = video.stat().st_size
        chunk, count = chunk_layout(size)
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
        body = {
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": size,
                "chunk_size": chunk,
                "total_chunk_count": count,
            }
        }
        if not allowed():
            raise SocialNotStarted("Not-Aus")
        status, _h, raw = self._request("POST", self.INIT, json.dumps(body).encode("utf-8"), headers, 30.0)
        _check(status, "TikTok-Entwurf starten")
        data = _json(raw).get("data") or {}
        upload_url, publish_id = data.get("upload_url"), data.get("publish_id")
        if not isinstance(upload_url, str) or not upload_url.startswith("https://") or not publish_id:
            raise SocialRejected("TikTok gab keine gültige Upload-Adresse zurück.")
        with video.open("rb") as handle:
            for index in range(count):
                start = index * chunk
                end = size - 1 if index == count - 1 else start + chunk - 1  # the last chunk takes the rest
                if not allowed():  # before EVERY chunk; after the first one the outcome counts as unclear
                    if index == 0:
                        raise SocialNotStarted("Not-Aus")
                    raise SocialTransient("Not-Aus mitten im Upload")
                handle.seek(start)
                part = handle.read(end - start + 1)
                put = {"Content-Type": mime_of(video), "Content-Range": f"bytes {start}-{end}/{size}"}
                status, _h, _raw = self._request("PUT", upload_url, part, put, 600.0)
                _check(status, "TikTok-Upload")
        return str(publish_id)

    def find(self, post: Post, channel: Channel) -> str | None:
        raise SocialTransient(
            "TikTok-Entwürfe lassen sich nicht nachschlagen — bitte in der TikTok-App prüfen."
        )

    LIST = "https://open.tiktokapis.com/v2/video/list/?fields=id,create_time,share_url,video_description"

    def recent(self, channel: Channel) -> list[tuple[str, int, str, str]]:
        """(id, created unix s, link, text) of the channel's newest 20 posted videos — Noah posts a draft by
        hand, this finds its link for the campaign. Only tiktok.com links, no tracking part."""
        token = self._token(channel.id)
        if not token:
            return []
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}
        try:
            status, _h, raw = self._request("POST", self.LIST, b'{"max_count": 20}', headers, 20.0)
        except (TimeoutError, OSError, ssl.SSLError, http.client.HTTPException):
            raise SocialTransient("TikTok nicht erreichbar.") from None
        _check(status, "TikTok-Videos")
        found = []
        for item in (_json(raw).get("data") or {}).get("videos") or []:
            if not isinstance(item, dict):
                continue
            vid, created = str(item.get("id") or ""), item.get("create_time")
            link = str(item.get("share_url") or "").split("?")[0]
            if not (
                vid.isdigit() and isinstance(created, int) and link.startswith("https://www.tiktok.com/")
            ):
                continue
            found.append((vid, created, link, str(item.get("video_description") or "")))
        return found


class InstagramReels:
    """Reels need a public video URL (the core on the VPS, M5d) — until then honestly not connected."""

    def __init__(self, keys_get: Callable[[str], str | None]) -> None:
        self._keys = keys_get

    def connected(self, channel_id: str = "") -> bool:
        return False

    def upload(self, post: Post, video: Path, channel: Channel, allowed: Callable[[], bool]) -> str:
        raise SocialRejected("Instagram braucht eine öffentliche Video-Adresse — kommt mit dem VPS (M5d).")

    def find(self, post: Post, channel: Channel) -> str | None:
        raise SocialTransient("Instagram noch nicht verbunden.")


def platforms(
    keys_get: Callable[[str], str | None],
    quota: YouTubeQuota | None = None,
    tiktok_keys: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """``tiktok_keys``: the process's one ``TikTokTokens.get`` (shared with the stats, see there)."""
    return {
        "youtube": YouTube(keys_get, quota=quota),
        "tiktok": TikTokDraft(tiktok_keys or keys_get),
        "instagram": InstagramReels(keys_get),
    }
