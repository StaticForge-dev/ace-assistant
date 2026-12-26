"""Instagram + TikTok numbers and Instagram comments (PLAN §14 „Analytics: … IG Insights, TikTok Display API,
Browser-Lesen im Ace-Profil als Fallback“; „Instagram: … Kommentare per Polling“).

* **Instagram** (Instagram API with Instagram Login, ``graph.instagram.com``, ``INSTAGRAM_ACCESS_TOKEN``): the
  followers, the newest media with likes/comments, and the comments of a medium.
* **TikTok** (Display API, ``TIKTOK_ACCESS_TOKEN`` with ``user.info.stats`` + ``video.list``): followers and
  the newest videos with their views.
* **Browser fallback** (``profile_counts``): when an API is not connected, the PUBLIC profile page of Noah's
  own account (``config/analytics.yaml``) is read in Ace's own Chrome profile and its counters are taken by
  fixed patterns — nothing is guessed: a page that does not show them gives „nicht lesbar“.

Tokens only ever go in the ``Authorization`` header (never in a URL or a log). Every number is checked
(``_count``); an answer of the wrong shape is an error, never a zero.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from ace_core.social_platforms import Request, https_request

from .performance import _count

IG_API = "https://graph.instagram.com"
TT_USER = "https://open.tiktokapis.com/v2/user/info/?fields=follower_count"
TT_VIDEOS = (
    "https://open.tiktokapis.com/v2/video/list/"
    "?fields=id,create_time,view_count,like_count,comment_count,video_description"
)
_HANDLE = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_MEDIA_ID = re.compile(r"^[0-9]{1,30}$")
_CURSOR = re.compile(r"^[A-Za-z0-9_=-]{1,400}$")
COMMENT_PAGES = 20


class StatsError(RuntimeError):
    """German, goes to Noah as is."""


def _text(value: Any, cap: int) -> str:
    return " ".join(str(value).split())[:cap] if isinstance(value, str) else ""


def _when(value: Any) -> datetime | None:
    """ISO time (Instagram) or Unix seconds (TikTok) → aware UTC datetime; anything else → None."""
    try:
        if isinstance(value, int) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, UTC)
        if isinstance(value, str):
            moment = datetime.fromisoformat(value.replace("+0000", "+00:00"))
            return moment if moment.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None
    return None


def _answer(status: int, raw: bytes, what: str) -> dict[str, Any]:
    if status != 200:
        raise StatsError(f"{what} antwortet {status}")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise StatsError(f"{what}: Antwort unlesbar") from None
    if not isinstance(data, dict):
        raise StatsError(f"{what}: Antwort hat eine unerwartete Form")
    error = data.get("error")  # TikTok always sends one ({"code": "ok"}), Instagram only on failure
    if error is not None and not (isinstance(error, dict) and error.get("code") == "ok"):
        raise StatsError(f"{what}: Fehler in der Antwort")
    return data


def _items(data: dict[str, Any], key: str, what: str) -> list[dict[str, Any]]:
    items = data.get(key)  # missing = a broken answer, never „nothing there“
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise StatsError(f"{what}: Antwort hat eine unerwartete Form")
    return items


@dataclass(frozen=True)
class Medium:
    id: str
    when: datetime | None
    likes: int | None
    comments: int | None
    views: int | None = None
    text: str = ""


@dataclass(frozen=True)
class Comment:
    id: str
    media_id: str
    username: str
    text: str
    when: datetime | None


class InstagramStats:
    def __init__(self, keys_get: Callable[[str], str | None], *, request: Request = https_request) -> None:
        self._keys = keys_get
        self._request = request

    def connected(self) -> bool:
        return bool(self._keys("INSTAGRAM_ACCESS_TOKEN"))

    def _get(self, path: str, what: str) -> dict[str, Any]:
        token = self._keys("INSTAGRAM_ACCESS_TOKEN") or ""
        status, _h, raw = self._request(
            "GET", f"{IG_API}{path}", None, {"Authorization": f"Bearer {token}"}, 20.0
        )
        return _answer(status, raw, what)

    def _pages(
        self,
        path: str,
        what: str,
        pages: int,
        done: Callable[[list[dict[str, Any]]], bool] = lambda _p: False,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Follows the ``after`` cursors: (items, more left). ``done(page)`` = the rest is not needed."""
        found: list[dict[str, Any]] = []
        seen: set[str] = set()
        after = ""
        for _ in range(max(1, pages)):
            data = self._get(path + (f"&after={after}" if after else ""), what)
            page = _items(data, "data", what)
            found += page
            paging = data.get("paging", {})
            if not isinstance(paging, dict) or not isinstance(paging.get("next", ""), str):
                raise StatsError(f"{what}: Antwort hat eine unerwartete Form")
            more = "next" in paging
            if not more or done(page):
                return found, more
            cursors = paging.get("cursors")
            after = cursors.get("after") if isinstance(cursors, dict) else None
            # more pages but no usable cursor = we cannot reach them: an error, never „that was all“
            if not isinstance(after, str) or not _CURSOR.match(after) or after in seen:
                raise StatsError(f"{what}: Antwort hat eine unerwartete Form")
            seen.add(after)
        return found, True

    def account(self) -> dict[str, int | None]:
        data = self._get("/me?fields=followers_count", "Instagram-Konto")
        return {"followers": _count(data.get("followers_count"))}

    def media(
        self, limit: int = 50, *, since: datetime | None = None, pages: int = 1
    ) -> tuple[list[Medium], bool]:
        """The newest media (newest first) and whether older ones are left. It pages on (at most ``pages``)
        until it has ``limit`` media — or, with ``since``, until a medium older than ``since`` shows up."""
        limit = max(1, min(int(limit), 100))
        ids: set[str] = set()

        def done(page: list[dict[str, Any]]) -> bool:
            ids.update(str(i.get("id")) for i in page)  # distinct: overlapping pages repeat a medium
            if since is None:
                return len(ids) >= limit
            stamps = [_when(i.get("timestamp")) for i in page]
            return any(w is not None and w < since for w in stamps)

        items, more = self._pages(
            f"/me/media?fields=id,timestamp,like_count,comments_count&limit={limit}",
            "Instagram-Beiträge", pages, done,
        )  # fmt: skip
        found: list[Medium] = []
        for item in items:
            media_id = str(item.get("id", ""))
            if not _MEDIA_ID.match(media_id):
                raise StatsError("Instagram-Beiträge: Antwort hat eine unerwartete Form")
            if any(m.id == media_id for m in found):
                continue  # a new post shifted the pages: the same medium twice
            found.append(
                Medium(media_id, _when(item.get("timestamp")), _count(item.get("like_count")),
                       _count(item.get("comments_count")))
            )  # fmt: skip
        return found, more

    def comments(self, media_id: str) -> list[Comment]:
        """ALL comments of a medium (50 per page) — more than ``COMMENT_PAGES`` pages is an error."""
        if not _MEDIA_ID.match(media_id):
            raise StatsError("Ungültige Beitrags-Id")
        items, more = self._pages(
            f"/{media_id}/comments?fields=id,text,username,timestamp&limit=50", "Kommentare", COMMENT_PAGES
        )
        if more:
            raise StatsError(f"Kommentare: mehr als {COMMENT_PAGES * 50} an einem Beitrag")
        found: list[Comment] = []
        for item in items:
            comment_id = str(item.get("id", ""))
            if not _MEDIA_ID.match(comment_id):
                raise StatsError("Kommentare: Antwort hat eine unerwartete Form")
            if any(c.id == comment_id for c in found):
                continue
            found.append(
                Comment(comment_id, media_id, _text(item.get("username"), 40) or "?",
                        _text(item.get("text"), 500), _when(item.get("timestamp")))
            )  # fmt: skip
        return found


class TikTokStats:
    def __init__(self, keys_get: Callable[[str], str | None], *, request: Request = https_request) -> None:
        self._keys = keys_get
        self._request = request

    def connected(self) -> bool:
        return bool(self._keys("TIKTOK_ACCESS_TOKEN"))

    def _headers(self) -> dict[str, str]:
        token = self._keys("TIKTOK_ACCESS_TOKEN") or ""
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"}

    def account(self) -> dict[str, int | None]:
        status, _h, raw = self._request("GET", TT_USER, None, self._headers(), 20.0)
        user = (_answer(status, raw, "TikTok-Konto").get("data") or {}).get("user")
        if not isinstance(user, dict):
            raise StatsError("TikTok-Konto: Antwort hat eine unerwartete Form")
        return {"followers": _count(user.get("follower_count"))}

    def videos(self, pages: int = 5) -> tuple[list[Medium], bool]:
        """The newest videos (20 per page, at most ``pages``) and whether there are older ones left."""
        found: list[Medium] = []
        cursor: int | None = None
        seen: set[int] = set()
        for _ in range(max(1, pages)):
            body: dict[str, Any] = {"max_count": 20} | ({"cursor": cursor} if cursor is not None else {})
            status, _h, raw = self._request(
                "POST", TT_VIDEOS, json.dumps(body).encode(), self._headers(), 20.0
            )
            data = _answer(status, raw, "TikTok-Videos").get("data")
            if not isinstance(data, dict):
                raise StatsError("TikTok-Videos: Antwort hat eine unerwartete Form")
            for item in _items(data, "videos", "TikTok-Videos"):
                video_id = str(item.get("id", ""))
                if not _MEDIA_ID.match(video_id):
                    raise StatsError("TikTok-Videos: Antwort hat eine unerwartete Form")
                if any(v.id == video_id for v in found):
                    continue
                found.append(Medium(video_id, _when(item.get("create_time")), _count(item.get("like_count")),
                                    _count(item.get("comment_count")), _count(item.get("view_count")),
                                    _text(item.get("video_description"), 2200)))  # fmt: skip
            more, cursor = data.get("has_more"), data.get("cursor")
            if not isinstance(more, bool):
                raise StatsError("TikTok-Videos: Antwort hat eine unerwartete Form")
            if not more:
                return found, False
            # more pages but no usable cursor = we cannot reach them: an error, never „that was all“
            if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor in seen:
                raise StatsError("TikTok-Videos: Antwort hat eine unerwartete Form")
            seen.add(cursor)
        return found, True


# --- browser fallback ---------------------------------------------------------------------------------------

PROFILE_URLS = {
    "youtube": "https://www.youtube.com/@{handle}",
    "instagram": "https://www.instagram.com/{handle}/",
    "tiktok": "https://www.tiktok.com/@{handle}",
}
_NUMBER = r"(\d[\d.,]*\s?(?:Mio\.?|Mrd\.?|Tsd\.?|[KMB])?)"
_LABELS = {
    "youtube": {"followers": r"(?:Abonnenten|subscribers)"},
    "instagram": {"followers": r"(?:[Ff]ollowers?)", "posts": r"(?:Beiträge|posts)"},
    "tiktok": {"followers": r"(?:[Ff]ollowers?)", "likes": r"(?:Likes|„Gefällt mir“-Angaben)"},
}
_SCALE = {
    "k": 1_000,
    "tsd": 1_000,
    "m": 1_000_000,
    "mio": 1_000_000,
    "b": 1_000_000_000,
    "mrd": 1_000_000_000,
}


def load_profiles(path: Path) -> dict[str, str]:
    """``config/analytics.yaml`` → {platform: handle}; only well-formed handles of known platforms."""
    try:
        data = yaml.safe_load(path.read_text("utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return {}
    profiles = data.get("profiles") if isinstance(data, dict) else None
    if not isinstance(profiles, dict):
        return {}
    found = {}
    for platform, handle in profiles.items():
        clean = str(handle or "").strip().lstrip("@")
        if platform in PROFILE_URLS and _HANDLE.match(clean):
            found[str(platform)] = clean
    return found


def parse_count(text: str) -> tuple[int, bool] | None:
    """„12.345“ → (12345, exact) · „1,2 Mio.“ / „4.5M“ / „12K“ → (≈ value, rounded) · anything else → None.

    With a suffix the separator is a decimal point; without one, dots and commas group thousands."""
    match = re.fullmatch(r"(\d[\d.,]*)\s?(Mio\.?|Mrd\.?|Tsd\.?|[KMB])?", text.strip())
    if match is None:
        return None
    digits, suffix = match.group(1), (match.group(2) or "").rstrip(".").lower()
    if not suffix:
        if not re.fullmatch(r"\d{1,3}(?:[.,]\d{3})*|\d+", digits):
            return None
        return int(re.sub(r"[.,]", "", digits)), True
    if not re.fullmatch(r"\d+(?:[.,]\d+)?", digits):
        return None
    return int(round(float(digits.replace(",", ".")) * _SCALE[suffix])), False


HEADER = 300  # characters after the handle: the counters stand there on all three pages, the bio after them


def profile_counts(platform: str, text: str, handle: str) -> dict[str, tuple[int, bool]]:
    """The counters in the profile HEADER of a public page: a whole number right before its label.

    Only the stretch right after one of the places Noah's handle stands counts (the page title comes first;
    the counters come before his bio; comments and other people's words come far later). Two different
    numbers for one counter, or a number glued to another number or sign (``1 234``, ``-5``), = unreadable."""
    whole = r"(?<![\w.])" + re.escape(handle) + r"(?![\w.])"  # „@notnoah“ is not „noah“ (Codex 27.03)
    for start in (m.start() for m in re.finditer(whole, text, re.I)):
        header = text[start : start + len(handle) + HEADER]
        found: dict[str, tuple[int, bool]] = {}
        seen = False
        for name, label in _LABELS.get(platform, {}).items():
            values = set()
            for match in re.finditer(r"(?<![\w.,])" + _NUMBER + r"\s*" + label + r"\b", header):
                glued = header[: match.start()].rstrip()[-1:] in tuple("0123456789.,+-−")
                values.add(None if glued else parse_count(match.group(1)))
            seen = seen or bool(values)
            if len(values) == 1 and (value := values.pop()) is not None:
                found[name] = value
        if seen:
            return found
    return {}
