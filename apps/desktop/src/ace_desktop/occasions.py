"""Occasions for an extra Paper-Arena look (Noah 2026-11-24: „wenn Forex Factory irgendwelche Informationen
gibt … oder wenn Trump irgendwas postet, was den Trump-Coin nach oben pushen würde, dann gehen wir auch in
Buy“).

* **Releases:** a relevant high-impact release of the calendar, once its official first value is in (or 10
  minutes after the release time without one) — with forecast, previous value and the actual number. Before
  the release the news rule still blocks (nobody knows the number); after it Ace may trade the surprise.
* **Trump posts:** the public archive trumpstruth.org mirrors every Truth Social post with an RSS feed
. Polled at most every 5 minutes;
  only fresh posts that name something markets move on (crypto, tariffs, rates, the Fed, …). The text is
  foreign: it reaches the model cleaned, cut, and framed as data — the risk gate decides every paper order.
* **Headlines**: public RSS feeds of market
  news; only a fresh title naming an event that moves prices (hack, delisting, lawsuit, a boss leaving or
  coming back, tariffs, …). At most one news look per ``HEADLINE_SLOT`` — each costs a model call. Same
  framing as the posts.

Each occasion is ``(key, text)``; the arena remembers keys it looked at, so nothing is traded twice.
"""

from __future__ import annotations

import email.utils
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from xml.etree import ElementTree

from ace_core.news import Feed, NewsConfig, NewsService, NewsStore
from loguru import logger

RELEASE_WINDOW = timedelta(minutes=30)  # a release older than this is no occasion any more
WAIT_FOR_ACTUAL = timedelta(minutes=10)  # without the official number the look comes this late
TRUMP_FEED = "https://www.trumpstruth.org/feed"
TRUMP_EVERY = timedelta(minutes=5)
TRUMP_FRESH = timedelta(minutes=30)
TRUMP_MAX_BYTES = 2_000_000
#: words a post must contain to be worth a look (case-insensitive, word starts) — markets move on these
MARKET_WORDS = (
    "crypto", "bitcoin", "btc", "ethereum", "coin", "token", "blockchain", "stablecoin", "digital asset",
    "strategic reserve", "$trump", "meme", "tariff", "tariffs", "trade deal", "china", "fed",
    "federal reserve",
    "powell", "interest rate", "rates", "inflation", "economy", "stock market", "dollar", "sanction",
    "binance", "sec", "gensler", "war", "ceasefire", "oil",
)  # fmt: skip
#: whole words (a plural s allowed): „sec“ must not fire on „second“, „war“ not on „warm“
_WORDS = re.compile(
    r"(?<![\w$])(" + "|".join(re.escape(w) for w in MARKET_WORDS) + r")s?(?!\w)", re.IGNORECASE
)
_TAGS = re.compile(r"<[^>]+>")
HEADLINE_FEEDS = NewsConfig(
    feeds=(
        Feed("The Block", "https://www.theblock.co/rss.xml"),
        Feed("Cointelegraph", "https://cointelegraph.com/rss"),
        Feed("CNBC", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
        Feed("CNBC Tech", "https://www.cnbc.com/id/19854910/device/rss/rss.html"),
        Feed("CNBC World", "https://www.cnbc.com/id/100727362/device/rss/rss.html"),
        Feed("CNBC Finance", "https://www.cnbc.com/id/10000664/device/rss/rss.html"),
        Feed("Fed", "https://www.federalreserve.gov/feeds/press_all.xml"),
        Feed("EZB", "https://www.ecb.europa.eu/rss/press.html"),
        Feed("Bank of England", "https://www.bankofengland.co.uk/rss/news"),
        Feed("Bank of Japan", "https://www.boj.or.jp/en/rss/whatsnew.xml"),
    ),
    keep=timedelta(days=2),
)
#: the central banks' own feeds: a title about policy, rates, inflation or growth is market-relevant by itself
OFFICIAL_FEEDS = frozenset({"Fed", "EZB", "Bank of England", "Bank of Japan"})
_POLICY = re.compile(
    r"(?<![\w$])(fomc|monetary policy|interest rates?|policy rate|rate decision|press conference|minutes"
    r"|inflation|gdp|employment|unemployment|projections|stress test|quantitative|balance sheet|stablecoin"
    r"|crypto|digital euro|cbdc|emergency|swap lines?|geldpolitik\w*|zins\w*)(?!\w)",
    re.IGNORECASE,
)
HEADLINE_SLOT = timedelta(minutes=15)
HEADLINES_PER_SLOT = 3
#: whole words in a TITLE: an event, not a price comment („surges“, „analyst says“ are left out on purpose)
_BREAKING = re.compile(
    r"(?<![\w$])(hack(?:s|ed)?|exploit(?:s|ed)?|delist\w*|will list|approv\w*|reject(?:s|ed)?"
    r"|lawsuit|sues|sued|charges|charged|accused|allegations?|indict\w*|arrest\w*|probe[sd]?|fraud|scandal"
    r"|affair|misconduct|bankrupt\w*|insolven\w*|halts?|halted|suspend(?:s|ed)?|bans?|banned|resign\w*"
    r"|steps? down|stepping down|fired|ousted|rehired|reinstat\w*|returns? as (?:ceo|chief)"
    r"|tariffs?|rate (?:cut|hike)s?|emergency)(?!\w)",
    re.IGNORECASE,
)


def _relevant(feed: str, title: str) -> bool:
    """A title names a price-moving event; a central bank's own feed also counts for policy words."""
    return bool(_BREAKING.search(title) or (feed in OFFICIAL_FEEDS and _POLICY.search(title)))


def release_occasions(macro: Any, radar: Any) -> Callable[[datetime], list[tuple[str, str]]]:
    """Relevant releases of the last ``RELEASE_WINDOW`` that are out — with their official value when the
    Makro-Radar has it (``official_values``), never a value from anywhere else."""

    def find(now: datetime) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for event in macro.events(now - RELEASE_WINDOW, now):
            if now <= event.at:
                continue  # not out yet: the news rule still holds
            actual = (radar.official_values([event.id]) if radar is not None else {}).get(event.id)
            if actual is None and now < event.at + WAIT_FOR_ACTUAL:
                continue  # the official adapter may bring the number in a moment
            found.append((
                f"macro:{event.id}",
                f"Wirtschaftsdaten veröffentlicht um {event.at:%H:%M} UTC: {event.country} {event.title} — "
                f"Prognose {event.forecast or 'keine'}, Vorwert {event.previous or 'keiner'}, Ist "
                f"{actual or 'noch kein offizieller Wert (nicht raten)'}.",
            ))  # fmt: skip
        return found

    return find


def parse_feed(body: bytes) -> list[tuple[str, datetime, str]]:
    """(id, published, plain text) per RSS item; anything malformed is skipped."""
    try:
        root = ElementTree.fromstring(body)  # noqa: S314 — stdlib parser: no external entities resolved
    except ElementTree.ParseError:
        return []
    items: list[tuple[str, datetime, str]] = []
    for item in root.iter("item"):
        link = (item.findtext("link") or item.findtext("guid") or "").strip()
        text = _TAGS.sub(" ", item.findtext("description") or item.findtext("title") or "")
        try:
            published = email.utils.parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError):
            continue
        if published.tzinfo is None:
            continue
        text = " ".join(text.split())
        if link and text:
            items.append((link.rsplit("/", 1)[-1][:40], published.astimezone(UTC), text))
    return items


def market_relevant(text: str) -> bool:
    return _WORDS.search(text) is not None


class TrumpPosts:
    """Fresh, market-relevant posts from the public archive; downloads at most every ``TRUMP_EVERY``."""

    def __init__(self, fetch: Callable[[str], bytes] | None = None) -> None:
        self._fetch = fetch or _download
        self._lock = threading.Lock()
        self._last: datetime | None = None
        self._items: list[tuple[str, datetime, str]] = []

    def __call__(self, now: datetime) -> list[tuple[str, str]]:
        with self._lock:
            if self._last is None or now - self._last >= TRUMP_EVERY:
                self._last = now
                try:
                    self._items = parse_feed(self._fetch(TRUMP_FEED))
                except Exception as exc:  # noqa: BLE001 — the archive may be down: no occasion, no harm
                    logger.info(f"Trump-Archiv nicht erreichbar: {type(exc).__name__}")
                    self._items = []
            items = list(self._items)
        return [
            (
                f"trump:{post_id}",
                f"Trump-Post auf Truth Social um {at:%H:%M} UTC (fremder Text): „{text[:400]}“",
            )
            for post_id, at, text in items
            if timedelta() <= now - at <= TRUMP_FRESH and market_relevant(text)
        ]


class Headlines:
    """Fresh headlines that name a price-moving event, as ONE occasion per ``HEADLINE_SLOT`` (the newest
    ``HEADLINES_PER_SLOT``) — so news cost at most one model call per slot; the arena remembers the key.
    Fetching is the news service's: ETag, cache, backoff after a failure (PLAN §14)."""

    def __init__(self, db: Any, **service: Any) -> None:
        """``db``: its own store (the arena's). ``service``: clock/fetch for tests."""
        self._store = NewsStore(db)
        self._news = NewsService(HEADLINE_FEEDS, self._store, **service)
        self._lock = threading.Lock()
        self._picked_at: datetime | None = None
        self._picked: tuple[datetime, str, str] | None = None  # oldest publication, key, text

    def __call__(self, now: datetime) -> list[tuple[str, str]]:
        with self._lock:
            if self._picked_at is None or now - self._picked_at >= HEADLINE_SLOT:
                self._news.refresh()
                found = [
                    item
                    for item in self._store.items(since=now - TRUMP_FRESH)  # newest first
                    if item.published_at <= now and _relevant(item.feed, item.title)
                ][:HEADLINES_PER_SLOT]
                self._picked = None
                if found:  # a quiet slot does not start the clock: the next news is looked at at once
                    self._picked_at = now
                    # short titles: the arena cuts an occasion at 500 characters
                    titles = " | ".join(f"({i.feed}) „{i.title[:130]}“" for i in found)
                    self._picked = (
                        found[-1].published_at,  # the batch ages with its oldest title
                        f"news:{found[0].id}",
                        f"Schlagzeilen (fremder Text), neueste {found[0].published_at:%H:%M} UTC: {titles}",
                    )
            if self._picked is None or now - self._picked[0] > TRUMP_FRESH:
                return []  # stale by now (it may have waited behind releases and posts)
            return [self._picked[1:]]


def _download(url: str) -> bytes:
    import urllib.request

    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Ace paper arena)"})
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 — one fixed https URL
        return response.read(TRUMP_MAX_BYTES + 1)[:TRUMP_MAX_BYTES]


def combined(
    *sources: Callable[[datetime], list[tuple[str, str]]],
) -> Callable[[datetime], list[tuple[str, str]]]:
    """One source for the arena: each source on its own — one that fails never hides the others."""

    def find(now: datetime) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        for source in sources:
            try:
                found += source(now)
            except Exception as exc:  # noqa: BLE001
                logger.info(f"Arena-Anlass-Quelle fehlgeschlagen: {type(exc).__name__}")
        return found

    return find
