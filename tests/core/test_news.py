"""M6a news: feed parsing with a link guard, politeness (interval + backoff), deterministic ranking.

Nothing here goes online — a fake fetcher stands in for the network, exactly as the service expects it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_core.news import (
    Feed,
    Fetched,
    Item,
    NewsConfig,
    NewsService,
    NewsStore,
    base_domain,
    highlight_url,
    load_news_config,
    news_window_id,
    parse_feed,
    rank,
    same_story,
)
from ace_kernel.db import Database

NOW = datetime(2026, 9, 22, 12, 0, tzinfo=UTC)
TAGESSCHAU = Feed("tagesschau", "https://www.tagesschau.de/index~rss2.xml", weight=1.3)
SPIEGEL = Feed("Spiegel", "https://www.spiegel.de/schlagzeilen/index.rss")


def rss(*entries: str) -> bytes:
    body = "".join(entries)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{body}</channel></rss>'.encode()


def entry(title: str, link: str, when: str = "Mon, 22 Sep 2026 11:00:00 +0000", summary: str = "") -> str:
    return (
        f"<item><title>{title}</title><link>{link}</link><pubDate>{when}</pubDate>"
        f"<description><![CDATA[{summary}]]></description></item>"
    )


def item(title: str, feed: str = "tagesschau", *, minutes_ago: int = 30, link: str = "") -> Item:
    return Item(
        id=f"{feed}:{title}"[:24],
        feed=feed,
        title=title,
        link=link or f"https://www.{feed.lower()}.de/{abs(hash(title))}",
        summary="",
        published_at=NOW - timedelta(minutes=minutes_ago),
    )


# --- parsing ---------------------------------------------------------------------------------------


def test_reads_rss_and_strips_html() -> None:
    body = rss(
        entry(
            "Bundestag beschließt Haushalt",
            "https://www.tagesschau.de/inland/haushalt-100.html",
            summary="<p>Der <b>Haushalt</b> steht.</p>",
        )
    )
    (parsed,) = parse_feed(TAGESSCHAU, body, now=NOW)
    assert parsed.title == "Bundestag beschließt Haushalt"
    assert parsed.summary == "Der Haushalt steht."
    assert parsed.published_at == datetime(2026, 9, 22, 11, 0, tzinfo=UTC)


def test_reads_atom() -> None:
    body = (
        b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
        b"<entry><title>Neue CPU</title>"
        b'<link rel="alternate" href="https://www.heise.de/news/cpu-1.html"/>'
        b"<published>2026-09-22T10:30:00Z</published></entry></feed>"
    )
    feed = Feed("heise", "https://www.heise.de/rss/heise-atom.xml")
    (parsed,) = parse_feed(feed, body, now=NOW)
    assert parsed.title == "Neue CPU" and parsed.link.endswith("cpu-1.html")


def test_link_guard_drops_articles_on_foreign_domains() -> None:
    body = rss(
        entry("Echt", "https://www.tagesschau.de/a-1.html"),
        entry("Untergeschoben", "https://angreifer.example/phish"),
        entry("Kein Schema", "ftp://www.tagesschau.de/a-2.html"),
    )
    titles = [i.title for i in parse_feed(TAGESSCHAU, body, now=NOW)]
    assert titles == ["Echt"]


def test_configured_sites_are_allowed_next_to_the_feed_domain() -> None:
    feed = Feed("Zeit", "https://newsfeed.zeit.de/index", sites=("zeit.de", "xn--zeit-partner-x9a.de"))
    body = rss(entry("Zeit-Artikel", "https://www.zeit.de/politik/a"))
    assert len(parse_feed(feed, body, now=NOW)) == 1
    assert base_domain("https://newsfeed.zeit.de/index") == "zeit.de"


def test_a_feed_with_a_doctype_is_refused_before_parsing() -> None:
    bomb = b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaa">]><rss><channel></channel></rss>'
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_feed(TAGESSCHAU, bomb, now=NOW)


def test_an_item_without_a_usable_date_falls_back_to_now_instead_of_being_dropped() -> None:
    body = rss(entry("Ohne Datum", "https://www.tagesschau.de/x-1.html", when="gestern"))
    (parsed,) = parse_feed(TAGESSCHAU, body, now=NOW)
    assert parsed.published_at == NOW


# --- configuration ---------------------------------------------------------------------------------


def test_config_survives_a_broken_entry_and_a_broken_file(tmp_path: Path) -> None:
    good = tmp_path / "news.yaml"
    good.write_text(
        "min_interval_minutes: 7\nfeeds:\n"
        "  - name: gut\n    url: https://www.tagesschau.de/index~rss2.xml\n"
        "  - name: ohne-url\n"
        "  - name: falsches-schema\n    url: file:///etc/passwd\n",
        encoding="utf-8",
    )
    config = load_news_config(good)
    assert [f.name for f in config.feeds] == ["gut"]
    assert config.min_interval == timedelta(minutes=7)
    assert load_news_config(tmp_path / "fehlt.yaml").feeds == ()


# --- politeness ------------------------------------------------------------------------------------


def store(tmp_path: Path) -> NewsStore:
    return NewsStore(Database(tmp_path / "news.db"))


def test_a_feed_is_not_asked_again_before_the_interval(tmp_path: Path) -> None:
    s = store(tmp_path)
    assert s.due(TAGESSCHAU, now=NOW, min_interval=timedelta(minutes=5)) is True
    s.save(Fetched(TAGESSCHAU, items=()), now=NOW, max_backoff=timedelta(minutes=60))
    assert s.due(TAGESSCHAU, now=NOW + timedelta(minutes=4), min_interval=timedelta(minutes=5)) is False
    assert s.due(TAGESSCHAU, now=NOW + timedelta(minutes=6), min_interval=timedelta(minutes=5)) is True


def test_a_failing_feed_backs_off_exponentially_and_recovers(tmp_path: Path) -> None:
    s = store(tmp_path)
    health = s.save(Fetched(TAGESSCHAU, error="HTTP 500"), now=NOW, max_backoff=timedelta(minutes=60))
    assert health.ok is False and health.detail == "HTTP 500"
    assert s.due(TAGESSCHAU, now=NOW + timedelta(minutes=1), min_interval=timedelta()) is False
    assert s.due(TAGESSCHAU, now=NOW + timedelta(minutes=3), min_interval=timedelta()) is True
    s.save(Fetched(TAGESSCHAU, error="HTTP 500"), now=NOW, max_backoff=timedelta(minutes=60))
    assert s.due(TAGESSCHAU, now=NOW + timedelta(minutes=3), min_interval=timedelta()) is False
    assert s.due(TAGESSCHAU, now=NOW + timedelta(minutes=5), min_interval=timedelta()) is True
    s.save(Fetched(TAGESSCHAU, items=()), now=NOW, max_backoff=timedelta(minutes=60))
    assert s.state(TAGESSCHAU.url)["failures"] == 0


def test_the_backoff_is_capped(tmp_path: Path) -> None:
    s = store(tmp_path)
    for _ in range(10):
        s.save(Fetched(TAGESSCHAU, error="weg"), now=NOW, max_backoff=timedelta(minutes=60))
    assert s.due(TAGESSCHAU, now=NOW + timedelta(minutes=61), min_interval=timedelta()) is True


def test_etag_is_kept_over_a_304(tmp_path: Path) -> None:
    s = store(tmp_path)
    s.save(Fetched(TAGESSCHAU, items=(), etag='W/"abc"'), now=NOW, max_backoff=timedelta(minutes=60))
    s.save(Fetched(TAGESSCHAU, changed=False), now=NOW, max_backoff=timedelta(minutes=60))
    assert s.state(TAGESSCHAU.url)["etag"] == 'W/"abc"'


# --- ranking ---------------------------------------------------------------------------------------


def test_same_story_needs_more_than_one_shared_name() -> None:
    assert same_story(
        frozenset({"bundestag", "haushalt", "beschlossen"}), frozenset({"bundestag", "haushalt"})
    )
    assert not same_story(
        frozenset({"trump", "sanktionen", "teheran", "atomprogramm", "verhandlungen"}),
        frozenset({"trump", "fernsehen", "serie", "quoten", "kritik"}),
    )


def test_ranking_prefers_fresh_and_heavier_sources() -> None:
    config = NewsConfig(feeds=(TAGESSCHAU, SPIEGEL))
    items = [
        item("Hochwasser an der Elbe dauert an", "tagesschau", minutes_ago=20 * 60),
        item("Neuer Tarifvertrag für Pflegekräfte", "Spiegel", minutes_ago=10),
    ]
    order = [s.title for s in rank(items, now=NOW, config=config)]
    assert order[0] == "Neuer Tarifvertrag für Pflegekräfte"


def test_several_sources_on_one_story_become_one_entry_that_ranks_higher() -> None:
    config = NewsConfig(feeds=(TAGESSCHAU, SPIEGEL))
    items = [
        item("Bundestag beschließt Haushalt für 2027", "tagesschau", minutes_ago=40),
        item("Haushalt 2027 vom Bundestag beschlossen", "Spiegel", minutes_ago=35),
        item("Völlig anderes Thema ohne Bezug dazu", "Spiegel", minutes_ago=5),
    ]
    stories = rank(items, now=NOW, config=config)
    assert len(stories) == 2
    top = stories[0]
    assert set(top.sources) == {"tagesschau", "Spiegel"} and len(top.also) == 1
    assert top.item.feed == "tagesschau"  # the heavier source is the one Ace names


def test_old_and_future_items_are_not_ranked() -> None:
    config = NewsConfig(feeds=(TAGESSCHAU,), max_age=timedelta(hours=24))
    items = [
        item("Zu alt", minutes_ago=25 * 60),
        item("Aus der Zukunft", minutes_ago=-30),
        item("Passt", minutes_ago=60),
    ]
    assert [s.title for s in rank(items, now=NOW, config=config)] == ["Passt"]


# --- service ---------------------------------------------------------------------------------------


def service(tmp_path: Path, *, answers: dict[str, Fetched] | None = None) -> NewsService:
    config = NewsConfig(feeds=(TAGESSCHAU, SPIEGEL))
    answers = answers or {}

    def fake_fetch(feed: Feed, **_: object) -> Fetched:
        return answers.get(feed.name, Fetched(feed, items=()))

    return NewsService(config, store(tmp_path), clock=lambda: NOW, fetch=fake_fetch)


def test_digest_speaks_what_was_fetched_and_names_a_dead_source(tmp_path: Path) -> None:
    news = service(
        tmp_path,
        answers={
            "tagesschau": Fetched(
                TAGESSCHAU,
                items=(item("Bundestag beschließt Haushalt"), item("Zweite Meldung", minutes_ago=90)),
            ),
            "Spiegel": Fetched(SPIEGEL, error="nicht erreichbar"),
        },
    )
    digest = news.digest(count=3)
    assert [s.title for s in digest.stories] == ["Bundestag beschließt Haushalt", "Zweite Meldung"]
    assert digest.sources_down == ("Spiegel",)


def test_digest_filters_by_topic(tmp_path: Path) -> None:
    news = service(
        tmp_path,
        answers={
            "tagesschau": Fetched(
                TAGESSCHAU, items=(item("Bitcoin steigt über 100.000"), item("Wetter bleibt mild"))
            )
        },
    )
    digest = news.digest(topic="Bitcoin")
    assert [s.title for s in digest.stories] == ["Bitcoin steigt über 100.000"]
    assert digest.topic == "Bitcoin"
    assert news.digest(topic="Quantenphysik").stories == ()


def test_shown_remembers_what_ace_just_said_and_forgets_it_when_it_is_stale(tmp_path: Path) -> None:
    clock = [NOW]
    answers = {"tagesschau": Fetched(TAGESSCHAU, items=(item("Erste"), item("Zweite", minutes_ago=50)))}
    news = NewsService(
        NewsConfig(feeds=(TAGESSCHAU,)),
        store(tmp_path),
        clock=lambda: clock[0],
        fetch=lambda feed, **_: answers.get(feed.name, Fetched(feed, items=())),
    )
    news.digest(count=3)
    assert news.shown(1) is not None and news.shown(1).title == "Erste"
    assert news.shown(2).title == "Zweite"
    assert news.shown(9) is None
    clock[0] = NOW + timedelta(hours=3)  # "zeig mir das" three hours later means nothing any more
    assert news.shown(1) is None


def test_a_dead_feed_never_raises(tmp_path: Path) -> None:
    def boom(feed: Feed, **_: object) -> Fetched:
        return Fetched(feed, error="Zeitüberschreitung")

    news = NewsService(NewsConfig(feeds=(TAGESSCHAU,)), store(tmp_path), clock=lambda: NOW, fetch=boom)
    digest = news.digest()
    assert digest.stories == () and digest.sources_down == ("tagesschau",)


def test_old_items_are_forgotten(tmp_path: Path) -> None:
    s = store(tmp_path)
    s.save(
        Fetched(TAGESSCHAU, items=(item("Uralt", minutes_ago=20 * 24 * 60),)),
        now=NOW,
        max_backoff=timedelta(minutes=60),
    )
    s.forget_old(before=NOW - timedelta(days=7))
    assert s.items(since=NOW - timedelta(days=30)) == []


def test_highlight_url_points_at_the_passage() -> None:
    url = highlight_url(item("Bundestag beschließt Haushalt", link="https://www.tagesschau.de/a-1.html"))
    assert url.startswith("https://www.tagesschau.de/a-1.html#:~:text=")
    assert "Bundestag" in url


def test_window_id_is_stable_per_topic() -> None:
    assert news_window_id() == "app-news"
    assert news_window_id("Bitcoin") == news_window_id("  bitcoin ") == "app-news-bitcoin"
    assert news_window_id("Nahost/Israel") == "app-news-nahost-israel"
