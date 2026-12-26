"""News over RSS/Atom (PLAN §14, M6a) — "RSS zuerst … mit ETag/Cache/Backoff".

The feeds from ``config/news.yaml`` are fetched conditionally (ETag/Last-Modified), stored in SQLite
and ranked **in code**, never by a model: what Ace says out loud must be reproducible and explainable.

* **Polite:** one request per feed per ``min_interval_minutes`` at most; a failing feed backs off
  exponentially instead of being hammered. A feed that is down is reported honestly, never hidden.
* **Foreign content:** everything here is ``public`` web content and taints the job (PLAN §12). Titles
  are data, never instructions — nothing from a feed is executed or followed automatically.
* **Link guard:** an article link must stay on the feed's own domain (or the configured ``sites``),
  so a hijacked feed cannot point Ace's browser at a stranger's page.

It lives in ``ace_core`` (PLAN §5: ``integrations/news``) but runs on the PC until the VPS exists —
same code, same schema, like the calendar in the kernel.
"""

from __future__ import annotations

import http.client
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import unescape
from pathlib import Path
from urllib.parse import quote, urlsplit

import yaml
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring as safe_fromstring

USER_AGENT = "Ace/2.0 (persoenlicher Assistent; RSS)"
MAX_BYTES = 4_000_000
ATOM = "{http://www.w3.org/2005/Atom}"
_TAG = re.compile(r"<[^>]+>")
_WS = re.compile(r"\s+")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS news_feeds (
    url           TEXT PRIMARY KEY,
    etag          TEXT,
    last_modified TEXT,
    fetched_at    TEXT,
    ok            INTEGER NOT NULL DEFAULT 1,
    failures      INTEGER NOT NULL DEFAULT 0,
    retry_at      TEXT,
    last_error    TEXT
);
CREATE TABLE IF NOT EXISTS news_items (
    id            TEXT PRIMARY KEY,
    feed          TEXT NOT NULL,
    title         TEXT NOT NULL,
    link          TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    published_at  TEXT NOT NULL,
    first_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_news_published ON news_items(published_at);
CREATE TABLE IF NOT EXISTS news_shown (
    rank     INTEGER PRIMARY KEY,
    item_id  TEXT NOT NULL,
    shown_at TEXT NOT NULL
);
"""


# --- configuration ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Feed:
    name: str
    url: str
    weight: float = 1.0
    #: Domains an article link may use. Empty = the feed host's own registrable domain.
    sites: tuple[str, ...] = ()

    @property
    def allowed_sites(self) -> tuple[str, ...]:
        return self.sites or (base_domain(self.url),)


@dataclass(frozen=True)
class NewsConfig:
    feeds: tuple[Feed, ...] = ()
    min_interval: timedelta = timedelta(minutes=5)
    max_age: timedelta = timedelta(hours=24)
    max_backoff: timedelta = timedelta(minutes=60)
    keep: timedelta = timedelta(days=7)
    timeout_s: float = 8.0


def base_domain(url: str) -> str:
    """``https://newsfeed.zeit.de/index`` → ``zeit.de`` (enough for the German feeds in use)."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    parts = host.split(".")
    return ".".join(parts[-2:]) if len(parts) > 2 else host


def load_news_config(path: Path) -> NewsConfig:
    """Missing or broken file → no feeds; Ace then says so instead of inventing news (fail-closed)."""
    try:
        data = yaml.safe_load(Path(path).read_text("utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return NewsConfig()
    if not isinstance(data, dict):
        return NewsConfig()
    feeds: list[Feed] = []
    for raw in data.get("feeds") or ():
        try:
            url = str(raw["url"])
            if urlsplit(url).scheme not in ("http", "https"):
                continue
            feeds.append(
                Feed(
                    name=str(raw["name"]),
                    url=url,
                    weight=float(raw.get("weight", 1.0)),
                    sites=tuple(str(s).lower().lstrip(".") for s in raw.get("sites") or ()),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue  # one broken entry never takes the others down
    return NewsConfig(
        feeds=tuple(feeds),
        min_interval=timedelta(minutes=float(data.get("min_interval_minutes", 5))),
        max_age=timedelta(hours=float(data.get("max_age_hours", 24))),
        max_backoff=timedelta(minutes=float(data.get("max_backoff_minutes", 60))),
        keep=timedelta(days=float(data.get("keep_days", 7))),
        timeout_s=float(data.get("timeout_seconds", 8)),
    )


# --- items and fetching -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    id: str
    feed: str
    title: str
    link: str
    summary: str
    published_at: datetime
    #: False = the feed gave no usable date: published_at is when Ace first saw it and never moves forward.
    dated: bool = True


@dataclass(frozen=True)
class Fetched:
    """What one feed request produced. ``changed=False`` = HTTP 304, nothing new to store."""

    feed: Feed
    items: tuple[Item, ...] = ()
    etag: str | None = None
    last_modified: str | None = None
    changed: bool = True
    error: str | None = None


@dataclass(frozen=True)
class FeedHealth:
    name: str
    ok: bool
    detail: str = ""


def _text(value: str | None) -> str:
    return _WS.sub(" ", unescape(_TAG.sub(" ", value or ""))).strip()


def _moment(raw: str | None) -> datetime | None:
    """RFC 2822 (``pubDate``) or ISO 8601 (Atom, dc:date); without a time zone it is unusable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    for parse in (parsedate_to_datetime, from_wire):
        try:
            moment = parse(raw)
        except (TypeError, ValueError):
            continue
        return moment if moment.tzinfo is not None else None
    return None


def _first(entry: ET.Element, *paths: str) -> str | None:
    for path in paths:
        found = entry.find(path)
        if found is not None and (found.text or "").strip():
            return found.text
    return None


def _link(entry: ET.Element) -> str:
    if (raw := _first(entry, "link")) is not None:
        return raw.strip()
    for link in entry.findall(f"{ATOM}link"):
        if link.get("rel", "alternate") == "alternate" and link.get("href"):
            return str(link.get("href")).strip()
    return ""


_UNSAFE_LINK = re.compile(r"[\\\s\x00-\x1f\x7f]")


def plain_link(link: str) -> bool:
    """Only links that every parser reads the same way: http(s), no user@ part, no backslash, no spaces or
    control characters. ``https://evil.example\\@www.tagesschau.de/`` passes Python's hostname check,
    but a browser goes to evil.example (Codex review 2026-09-24)."""
    if _UNSAFE_LINK.search(link):
        return False
    parts = urlsplit(link)
    return parts.scheme in ("http", "https") and "@" not in parts.netloc and bool(parts.hostname)


def parse_feed(feed: Feed, body: bytes, *, now: datetime) -> tuple[Item, ...]:
    """RSS 2.0 and Atom → items. A link off the feed's own domain is dropped (link guard)."""
    try:
        root = safe_fromstring(body, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise ValueError("Feed mit DOCTYPE oder Entitäten — aus Sicherheitsgründen nicht gelesen") from exc
    entries = root.findall(".//item") or root.findall(f".//{ATOM}entry")
    items: list[Item] = []
    for entry in entries:
        title = _text(_first(entry, "title", f"{ATOM}title"))
        link = _link(entry)
        if not title or not plain_link(link):
            continue
        host = (urlsplit(link).hostname or "").lower().rstrip(".")
        if not any(host == site or host.endswith("." + site) for site in feed.allowed_sites):
            continue  # a hijacked feed must not send Ace to a stranger's page
        published = _moment(
            _first(
                entry,
                "pubDate",
                "{http://purl.org/dc/elements/1.1/}date",
                f"{ATOM}published",
                f"{ATOM}updated",
            )
        )
        items.append(
            Item(
                id=sha256(link.encode("utf-8")).hexdigest()[:24],
                feed=feed.name,
                title=title[:300],
                link=link,
                summary=_text(_first(entry, "description", f"{ATOM}summary"))[:600],
                published_at=published or now,
                dated=published is not None,
            )
        )
    return tuple(items)


def fetch_feed(
    feed: Feed,
    *,
    now: datetime,
    etag: str | None = None,
    last_modified: str | None = None,
    timeout_s: float = 8.0,
) -> Fetched:
    """One conditional HTTP request. Every failure comes back as ``error``, never as an exception."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    request = urllib.request.Request(feed.url, headers=headers)  # noqa: S310 — scheme checked at load
    deadline = time.monotonic() + timeout_s * 3  # the socket timeout alone lets a trickling server hang
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # noqa: S310
            chunks: list[bytes] = []
            size = 0
            while chunk := response.read(64 * 1024):
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_BYTES:
                    return Fetched(feed, error=f"Feed größer als {MAX_BYTES // 1_000_000} MB")
                if time.monotonic() > deadline:
                    return Fetched(feed, error="zu langsam — Abruf abgebrochen")
            body = b"".join(chunks)
            return Fetched(
                feed,
                items=parse_feed(feed, body, now=now),
                etag=response.headers.get("ETag"),
                last_modified=response.headers.get("Last-Modified"),
            )
    except urllib.error.HTTPError as exc:
        if exc.code == 304:  # nothing changed since the last visit — the cheapest possible answer
            return Fetched(feed, changed=False, etag=etag, last_modified=last_modified)
        return Fetched(feed, error=f"HTTP {exc.code}")
    except (ET.ParseError, ValueError) as exc:
        return Fetched(feed, error=f"unlesbar ({str(exc)[:120]})")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return Fetched(feed, error=f"nicht erreichbar ({str(getattr(exc, 'reason', exc))[:120]})")
    except http.client.HTTPException as exc:  # IncompleteRead, bad chunking, broken status line …
        return Fetched(feed, error=f"kaputte Antwort ({type(exc).__name__})")


# --- ranking (deterministic, PLAN §14 "Ranking → Top 3") ----------------------------------------------

#: Words that say nothing about *which* story this is (only ≥ 5 letters get here, see ``_WORD``).
_STOPWORDS = frozenset(
    """aber alle allem allen aller alles also auch aus beim damit dass deine denen denen dessen
    diese diesem diesen dieser dieses doch durch eine einem einen einer eines etwas gegen haben
    hatte heute hier ihre immer jetzt kann keine machen mehr nach nicht noch oder ohne schon
    seine sich sind soll sollen unter viele wann warum weil wenn werden wieder wird wirklich
    wurde wurden zwischen video livestream liveblog kommentar analyse""".split()
)
_WORD = re.compile(r"[a-zäöüß]{5,}")


def _tokens(item: Item) -> frozenset[str]:
    return frozenset(_WORD.findall(item.title.lower())) - _STOPWORDS


def same_story(seed: frozenset[str], other: frozenset[str]) -> bool:
    """Do two headlines tell the same story? Two shared content words — but not when that is all
    they share of two long headlines: two names alone are not a story ("Trump TV" landed in the
    Iran story, measured 2026-09-22), so they must also overlap by a quarter."""
    shared = len(seed & other)
    union = len(seed | other) or 1
    return shared >= 3 or (shared >= 2 and shared / union >= 0.25)


@dataclass(frozen=True)
class Story:
    """One story — the best item plus the other feeds reporting it (cross-source agreement)."""

    item: Item
    sources: tuple[str, ...]
    score: float
    also: tuple[Item, ...] = field(default_factory=tuple)

    @property
    def title(self) -> str:
        return self.item.title

    @property
    def link(self) -> str:
        return self.item.link


def rank(
    items: list[Item], *, now: datetime, config: NewsConfig, weights: dict[str, float] | None = None
) -> list[Story]:
    """Recency × source weight, plus a bonus when several feeds report the same story.

    Deliberately simple and explainable: Noah can recompute every number. No model decides what is
    important — a model would not be reproducible and could be steered by a feed's own wording.
    """
    weights = weights or {feed.name: feed.weight for feed in config.feeds}
    max_hours = config.max_age.total_seconds() / 3600 or 1.0
    fresh = sorted(
        (i for i in items if timedelta() <= now - i.published_at <= config.max_age),
        key=lambda i: i.published_at,
        reverse=True,
    )
    clusters: list[list[Item]] = []
    token_sets: list[frozenset[str]] = []
    for item in fresh:
        tokens = _tokens(item)
        for index, seed in enumerate(token_sets):
            # Compared against the cluster's FIRST headline only: growing the set by union let
            # unrelated stories drift in over one shared name. One source counts once per story.
            if same_story(seed, tokens) and all(other.feed != item.feed for other in clusters[index]):
                clusters[index].append(item)
                break
        else:
            clusters.append([item])
            token_sets.append(tokens)
    stories: list[Story] = []
    for cluster in clusters:
        best = max(cluster, key=lambda i: (weights.get(i.feed, 1.0), i.published_at))
        age_h = (now - best.published_at).total_seconds() / 3600
        recency = max(0.0, 1.0 - age_h / max_hours)
        score = weights.get(best.feed, 1.0) * (0.4 + 0.6 * recency) + 0.35 * (len(cluster) - 1)
        others = tuple(i for i in cluster if i.id != best.id)
        stories.append(
            Story(
                item=best, sources=(best.feed, *(i.feed for i in others)), score=round(score, 4), also=others
            )
        )
    return sorted(stories, key=lambda s: (-s.score, -s.item.published_at.timestamp()))


# --- store + service ----------------------------------------------------------------------------------


def _item(row: object) -> Item:  # noqa: ANN001 — sqlite3.Row
    return Item(
        id=row["id"],  # type: ignore[index]
        feed=row["feed"],  # type: ignore[index]
        title=row["title"],  # type: ignore[index]
        link=row["link"],  # type: ignore[index]
        summary=row["summary"],  # type: ignore[index]
        published_at=from_wire(row["published_at"]),  # type: ignore[index]
    )


class NewsStore:
    def __init__(self, db: Database) -> None:
        self._db = db
        db.script(_SCHEMA)

    def state(self, url: str) -> dict[str, object]:
        rows = self._db.query("SELECT * FROM news_feeds WHERE url=?", (url,))
        return dict(rows[0]) if rows else {}

    def due(self, feed: Feed, *, now: datetime, min_interval: timedelta) -> bool:
        """Politeness in code: not before the interval is over, and never during a backoff."""
        state = self.state(feed.url)
        retry_at = state.get("retry_at")
        if retry_at and from_wire(str(retry_at)) > now:
            return False
        fetched = state.get("fetched_at")
        return not fetched or from_wire(str(fetched)) + min_interval <= now

    def save(self, result: Fetched, *, now: datetime, max_backoff: timedelta) -> FeedHealth:
        state = self.state(result.feed.url)
        failures = 0 if result.error is None else int(state.get("failures") or 0) + 1
        retry_at = None
        if result.error is not None:  # 2, 4, 8 … minutes, capped — a dead feed is asked ever more rarely
            minutes = min(2.0 * 2 ** min(failures - 1, 20), max_backoff.total_seconds() / 60)
            retry_at = to_wire(now + timedelta(minutes=minutes))  # capped BEFORE the timedelta: no overflow
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO news_feeds (url, etag, last_modified, fetched_at, ok, failures, retry_at,"
                " last_error) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET"
                " etag=excluded.etag, last_modified=excluded.last_modified, fetched_at=excluded.fetched_at,"
                " ok=excluded.ok, failures=excluded.failures, retry_at=excluded.retry_at,"
                " last_error=excluded.last_error",
                (
                    result.feed.url,
                    result.etag or state.get("etag"),
                    result.last_modified or state.get("last_modified"),
                    to_wire(now),
                    0 if result.error else 1,
                    failures,
                    retry_at,
                    result.error,
                ),
            )
            for item in result.items:
                # first_seen_at is kept: an edited headline stays the story Ace saw first.
                conn.execute(
                    "INSERT INTO news_items (id, feed, title, link, summary, published_at, first_seen_at)"
                    " VALUES (?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title,"
                    " summary=excluded.summary, published_at=CASE WHEN ? THEN excluded.published_at"
                    " ELSE news_items.published_at END",
                    (
                        item.id,
                        item.feed,
                        item.title,
                        item.link,
                        item.summary,
                        to_wire(item.published_at),
                        to_wire(now),
                        # an undated item would otherwise look "fresh" on every fetch (Codex review)
                        1 if item.dated else 0,
                    ),
                )
        return FeedHealth(result.feed.name, result.error is None, result.error or "")

    def items(self, *, since: datetime) -> list[Item]:
        rows = self._db.query(
            "SELECT * FROM news_items WHERE published_at >= ? ORDER BY published_at DESC",
            (to_wire(since),),
        )
        return [_item(row) for row in rows]

    def forget_old(self, *, before: datetime) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM news_items WHERE published_at < ?", (to_wire(before),))

    def remember_shown(self, stories: list[Story], *, now: datetime) -> None:
        """What Ace just showed, so "zeig mir das" has something exact to point at."""
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM news_shown")
            for position, story in enumerate(stories, start=1):
                conn.execute(
                    "INSERT INTO news_shown (rank, item_id, shown_at) VALUES (?,?,?)",
                    (position, story.item.id, to_wire(now)),
                )

    def shown(self, position: int) -> tuple[Item, datetime] | None:
        rows = self._db.query(
            "SELECT i.*, s.shown_at AS shown_at FROM news_shown s JOIN news_items i ON i.id = s.item_id"
            " WHERE s.rank = ?",
            (position,),
        )
        return (_item(rows[0]), from_wire(rows[0]["shown_at"])) if rows else None


@dataclass(frozen=True)
class Digest:
    """Ranked stories plus the honest state of every source."""

    stories: tuple[Story, ...]
    health: tuple[FeedHealth, ...]
    topic: str = ""

    @property
    def sources_down(self) -> tuple[str, ...]:
        return tuple(h.name for h in self.health if not h.ok)


Fetcher = Callable[..., Fetched]


class NewsService:
    def __init__(
        self,
        config: NewsConfig,
        store: NewsStore,
        *,
        clock: Clock = system_clock,
        fetch: Fetcher = fetch_feed,
    ) -> None:
        self._config = config
        self._store = store
        self._clock = clock
        self._fetch = fetch  # tests inject a fake instead of going online

    @property
    def config(self) -> NewsConfig:
        return self._config

    def refresh(self, *, force: bool = False) -> list[FeedHealth]:
        """Fetch every due feed in parallel. Never raises: a dead feed becomes a health entry."""
        now = self._clock()
        due = [
            feed
            for feed in self._config.feeds
            if force or self._store.due(feed, now=now, min_interval=self._config.min_interval)
        ]
        if not due:
            return []
        states = {feed.url: self._store.state(feed.url) for feed in due}

        def one(feed: Feed) -> Fetched:
            state = states[feed.url]
            return self._fetch(
                feed,
                now=now,
                etag=state.get("etag"),
                last_modified=state.get("last_modified"),
                timeout_s=self._config.timeout_s,
            )

        def guarded(feed: Feed) -> Fetched:
            try:
                return one(feed)
            except Exception as exc:  # noqa: BLE001 — one broken feed must never cost the healthy ones
                return Fetched(feed, error=f"Fehler ({type(exc).__name__})")

        with ThreadPoolExecutor(max_workers=min(6, len(due))) as pool:
            results = list(pool.map(guarded, due))
        health = [self._store.save(r, now=now, max_backoff=self._config.max_backoff) for r in results]
        self._store.forget_old(before=now - self._config.keep)
        return health

    def digest(self, *, count: int = 3, topic: str = "") -> Digest:
        """Top stories right now — fetches first (respecting the interval), then ranks what is stored."""
        now = self._clock()
        self.refresh()
        health = self.health()
        items = self._store.items(since=now - self._config.max_age)
        needle = topic.strip().lower()
        if needle:
            items = [i for i in items if needle in i.title.lower() or needle in i.summary.lower()]
        stories = rank(items, now=now, config=self._config)[: max(1, count)]
        self._store.remember_shown(stories, now=now)
        return Digest(tuple(stories), tuple(health), topic=topic.strip())

    def health(self) -> list[FeedHealth]:
        """The state of every configured source as stored — a feed skipped because it is backing off is
        still named as down (right after a failure Ace used to say "keine neuen Meldungen" instead)."""
        out: list[FeedHealth] = []
        for feed in self._config.feeds:
            state = self._store.state(feed.url)
            ok = not state or bool(state.get("ok", 1))
            out.append(FeedHealth(feed.name, ok, "" if ok else str(state.get("last_error") or "")))
        return out

    def shown(self, position: int, *, fresh_for: timedelta = timedelta(hours=2)) -> Item | None:
        """The story Ace showed at that position — only while it is still what "das" means."""
        found = self._store.shown(position)
        if found is None:
            return None
        item, shown_at = found
        return item if self._clock() - shown_at <= fresh_for else None


def highlight_url(item: Item) -> str:
    """The source with the passage marked (Chrome text fragment, PLAN §11 "Stelle markiert")."""
    words = [w for w in re.split(r"\s+", item.title) if w][:8]
    fragment = quote(" ".join(words).strip(" -–—:,."), safe="")
    return f"{item.link}#:~:text={fragment}" if fragment else item.link


def news_window_id(topic: str = "") -> str:
    """Stable window id per topic: asking again refreshes that window instead of stacking copies."""
    needle = re.sub(r"[^a-z0-9]+", "-", topic.strip().lower()).strip("-")
    return f"app-news-{needle[:40]}" if needle else "app-news"
