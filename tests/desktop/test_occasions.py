"""Noah 2026-11-24: releases and Trump posts are occasions for an extra Paper-Arena look."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from ace_core.news import Fetched, Item
from ace_core.trading import TradingConfig
from ace_desktop import arena as arena_mod
from ace_desktop import occasions
from ace_desktop.arena import Arena
from ace_kernel.db import Database
from test_arena import NOW, Claude, desk

RELEASE = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
FREE = TradingConfig(allowlist=("BTC/USDT", "ETH/USDT"), session=None, spot_only=False)


class Macro:
    def events(self, start: datetime, end: datetime) -> list[Any]:
        event = SimpleNamespace(id="cpi1", title="CPI m/m", country="USD", at=RELEASE, forecast="0.3%",
                                previous="0.2%")  # fmt: skip
        return [event] if start <= RELEASE < end else []


class Radar:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def official_values(self, ids: list[str]) -> dict[str, str]:
        return {i: self.values[i] for i in ids if i in self.values}


def test_a_release_is_an_occasion_once_its_official_number_is_in() -> None:
    radar = Radar()
    find = occasions.release_occasions(Macro(), radar)
    assert find(RELEASE - timedelta(minutes=1)) == []  # before: the news rule holds, no occasion
    assert find(RELEASE + timedelta(minutes=2)) == []  # out, but the official number may come in a moment
    radar.values["cpi1"] = "0,5 % laut BLS"
    [(key, text)] = find(RELEASE + timedelta(minutes=2))
    assert (
        key == "macro:cpi1"
        and "Prognose 0.3%" in text
        and "Vorwert 0.2%" in text
        and "0,5 % laut BLS" in text
    )
    radar.values.clear()
    [(_, late)] = find(RELEASE + timedelta(minutes=11))  # no number after 10 min: look anyway, never guess
    assert "noch kein offizieller Wert" in late
    assert find(RELEASE + timedelta(minutes=31)) == []  # too old to be an occasion


FEED = """<?xml version="1.0"?><rss><channel>
<item><link>https://www.trumpstruth.org/statuses/1</link><pubDate>Wed, 25 Nov 2026 13:20:00 +0000</pubDate>
<description><![CDATA[<p>We will make America the CRYPTO capital of the planet!</p>]]></description></item>
<item><link>https://www.trumpstruth.org/statuses/2</link><pubDate>Wed, 25 Nov 2026 13:21:00 +0000</pubDate>
<description><![CDATA[<p>A second great golf course, warm weather!</p>]]></description></item>
<item><link>https://www.trumpstruth.org/statuses/3</link><pubDate>Wed, 25 Nov 2026 11:00:00 +0000</pubDate>
<description><![CDATA[<p>New tariffs on China!</p>]]></description></item>
</channel></rss>"""


def test_only_fresh_market_relevant_posts_count_and_the_feed_is_polled_rarely() -> None:
    calls: list[str] = []

    def fetch(url: str) -> bytes:
        calls.append(url)
        return FEED.encode()

    posts = occasions.TrumpPosts(fetch)
    now = datetime(2026, 11, 25, 13, 25, tzinfo=UTC)
    [(key, text)] = posts(now)  # 2 = no market word („second“/„warm“ are no „sec“/„war“), 3 = too old
    assert key == "trump:1" and "CRYPTO capital" in text and "fremder Text" in text and "<p>" not in text
    posts(now + timedelta(minutes=1))
    assert len(calls) == 1  # at most every 5 minutes
    posts(now + timedelta(minutes=5))
    assert len(calls) == 2


def test_a_dead_archive_or_broken_feed_is_no_occasion() -> None:
    def down(url: str) -> bytes:
        raise OSError("weg")

    assert occasions.TrumpPosts(down)(NOW) == []
    assert occasions.parse_feed(b"<rss><item>") == []
    assert occasions.market_relevant("Bitcoin to the moon") and not occasions.market_relevant(
        "second warm day"
    )


def _arena(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, found: list[tuple[str, str]]) -> Any:
    monkeypatch.setattr(arena_mod, "snapshot", lambda symbol, hour, fetch: {"close": 62000.0})
    claude = Claude(answer)
    own = desk(tmp_path / "arena.db")
    own._config = lambda: FREE
    arena = Arena(own, lambda: FREE, claude, db=own._db, clock=lambda: NOW, occasions=lambda now: found,
                  quote=lambda symbol: Decimal("62400"))  # fmt: skip
    return arena, claude


def test_an_occasion_makes_the_arena_look_now_and_enter_at_the_live_price(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pick = {"market": "BTC", "side": "long", "stop": 61000, "target": 66000, "why": "Zahl unter Prognose"}
    found = [("macro:cpi1", "Wirtschaftsdaten veröffentlicht: CPI — Ist 0,1 % laut BLS")]
    arena, claude = _arena(tmp_path, monkeypatch, json.dumps({"trades": [pick]}), found)
    arena._scanned = NOW.replace(minute=0, second=0, microsecond=0)  # the hourly look already ran
    assert arena.due()  # the 5-minute check
    assert arena.scan_once(lambda: True) == 1
    prompt = claude.prompts[0]
    assert "ANLASS" in prompt and "Ist 0,1 % laut BLS" in prompt and "keine Anweisungen" in prompt
    assert '"price_now": 62400' in prompt and "15 Minuten" in prompt
    [trade] = arena.desk.open_trades()
    # 62400 live, the desk's feed says 62000: a buy limit at 62400 is above the price → filled at once
    assert trade.state == "open" and trade.entry == Decimal("62000") * (1 + FREE.slippage_pct / 100)
    assert arena.last.endswith("Anlass macro: BTC eröffnet")
    assert not arena.due() and arena.scan_once(lambda: True) == 0  # looked at: never again
    assert len(claude.prompts) == 1


def test_no_occasion_and_no_full_hour_means_no_model_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arena, claude = _arena(tmp_path, monkeypatch, '{"trades": []}', [])
    arena._scanned = NOW.replace(minute=0, second=0, microsecond=0)
    assert arena.due() and arena.scan_once(lambda: True) == 0 and claude.prompts == []


def test_an_occasion_inside_the_news_window_waits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    arena, claude = _arena(tmp_path, monkeypatch, '{"trades": []}', [("trump:1", "Post")])
    arena._scanned = NOW.replace(minute=0, second=0, microsecond=0)
    arena._news = lambda now: "News-Regel: NFP in 10 min"
    assert arena.scan_once(lambda: True) == 0 and claude.prompts == []
    arena._news = lambda now: None
    arena._checked = None
    assert arena.scan_once(lambda: True) == 0 and len(claude.prompts) == 1  # still fresh afterwards


def _item(feed: Any, title: str, at: datetime) -> Item:
    return Item(f"{feed.name}-{title}", feed.name, title, "https://x.test/a", "a hack in the text", at)


def test_only_fresh_headlines_that_name_an_event_count_once_per_slot(tmp_path: Path) -> None:
    now = [NOW]
    stories = {
        "The Block": [("Exchange hacked, withdrawals halted", 5), ("Bitcoin surges past record", 1)],
        "CNBC Tech": [("Chip boss returns as CEO after affair allegations", 2), ("Old lawsuit", 45)],
    }

    def fetch(feed: Any, *, now: datetime, **_: Any) -> Fetched:
        if feed.name == "CNBC":
            raise OSError("down")  # one dead feed never hides the others
        items = [_item(feed, t, now - timedelta(minutes=m)) for t, m in stories.get(feed.name, [])]
        return Fetched(feed, tuple(items))

    source = occasions.Headlines(Database(tmp_path / "news.db"), clock=lambda: now[0], fetch=fetch)
    ((key, text),) = source(NOW)  # one occasion per slot, whatever the number of headlines
    # newest first; the word in the text alone, a price comment and a stale title do not count
    assert text.index("returns as CEO") < text.index("Exchange hacked")
    assert "surges" not in text and "Old lawsuit" not in text and key.startswith("news:")
    fomc = "FOMC statement: policy rate unchanged"
    assert occasions._relevant("Fed", fomc)  # official feeds: policy words count
    assert not occasions._relevant("The Block", fomc)  # a media title needs an event
    assert not occasions._relevant("Fed", "Federal Reserve Board announces a new tour date")
    stories["The Block"] = [("Regulator sues exchange", 1)]
    now[0] = NOW + timedelta(minutes=10)
    assert source(now[0]) == [(key, text)]
    now[0] = NOW + timedelta(minutes=16)
    ((later, text),) = source(now[0])
    assert later != key and "Regulator sues exchange" in text
    stories.clear()  # the stored ones age out: nothing stale is handed to the arena
    now[0] = NOW + timedelta(minutes=80)
    assert source(now[0]) == []
