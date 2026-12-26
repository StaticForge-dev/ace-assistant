"""M6g acceptance: Paper-Signal → Journal → Telegram (and amounts never leave the HUD)."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from ace_core.trading import Market, Order, PaperDesk, load_trading_config
from ace_desktop.reflex.trading import parse
from ace_desktop.services import PaperClock
from ace_desktop.tools import ToolEnv
from ace_desktop.tools import trading as trading_tools
from ace_desktop.trading_view import TradingDesk, news_rule
from ace_kernel import build_kernel
from ace_kernel.db import Database
from ace_kernel.taint import ExecContext
from ace_kernel.tools import ToolRegistry
from ace_protocol.models import Window

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Clock:
    now = datetime(2026, 10, 6, 10, 30, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Feed:
    candles: list[list[Any]] = []

    def __call__(self, url: str, *, timeout_s: float = 10.0) -> bytes:
        if "ticker/price" in url:
            return json.dumps({"price": "62000"}).encode()
        if "category=spot" in url:
            return json.dumps({"result": {"list": [{"lastPrice": "62005"}]}}).encode()
        if "klines" in url:
            return json.dumps(self.candles).encode()
        raise AssertionError(url)


@pytest.fixture
def setup(tmp_path: Path) -> Any:
    kernel = build_kernel(config_dir=CONFIG, data_dir=None, host="desktop", chain="trading",
                          registry=ToolRegistry(), home=tmp_path)  # fmt: skip
    clock, feed = Clock(), Feed()
    config = load_trading_config(CONFIG / "trading.yaml")
    paper = PaperDesk(db=Database(tmp_path / "t.db"), config=lambda: config, market=Market(feed, clock),
                      killswitch=kernel.killswitch, news_block=lambda *_: None, clock=clock)  # fmt: skip
    desk = TradingDesk(paper, lambda: config)
    trading_tools.register(kernel.registry, ToolEnv(policy=kernel.policy, killswitch=kernel.killswitch,
                                                    data_dir=tmp_path, trading=desk))  # fmt: skip

    class S:
        pass

    s = S()
    s.kernel, s.desk, s.clock, s.feed = kernel, desk, clock, feed  # type: ignore[attr-defined]
    return s


def noah() -> ExecContext:
    return ExecContext(actor="noah", correlation_id=uuid.uuid4().hex)


def test_paper_signal_to_journal_to_telegram(setup: Any) -> None:
    """Acceptance M6g: Paper-Signal → Journal → Telegram."""
    s = setup
    out = s.kernel.executor.execute(
        "trading.paper_open", {"market": "BTC", "side": "long", "stop": "61000", "target": "64000"}, noah()
    )
    assert out.ok, out.error
    assert "62000" not in str(out.result)  # spoken: no price, no amount
    telegram: list[str] = []

    async def send(text: str) -> None:
        telegram.append(text)

    clock = PaperClock(s.desk, [send], killswitch=s.kernel.killswitch)
    asyncio.run(clock.round())
    assert telegram == ["Paper-Long BTC eröffnet — Details im Trading-Fenster."]
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [[int(t0.timestamp() * 1000), "62000", "64100", "61900", "64000"]]  # real OHLC (37.08)
    s.clock.now = t0 + timedelta(minutes=2)
    asyncio.run(clock.round())
    assert telegram[-1] == "Paper-Trade BTC geschlossen (Ziel) — Details im Trading-Fenster."
    asyncio.run(clock.round())
    assert len(telegram) == 2  # each event told once
    assert all("USDT" not in t and "64000" not in t for t in telegram)
    window = s.desk.window()
    Window.model_validate(window)
    texts = " ".join(i["detail"] for i in window["data"]["items"])
    assert "Ziel" in texts and "R" in texts
    assert "Vorschlag" not in json.dumps(window, ensure_ascii=False)


def test_refused_trade_names_the_rules(setup: Any) -> None:
    out = setup.kernel.executor.execute(
        "trading.paper_open", {"market": "BTC", "side": "short", "stop": "63000"}, noah()
    )
    assert not out.ok and "Ziel fehlt" in str(out.error)


def test_a_failed_channel_retries_the_notice(setup: Any) -> None:
    s = setup
    s.desk.open(Order("BTC/USDT", "long", Decimal("61000"), Decimal("64000")))

    async def down(text: str) -> None:
        raise ConnectionError("offline")

    asyncio.run(PaperClock(s.desk, [down], killswitch=s.kernel.killswitch).round())
    assert len(s.desk.unannounced()) == 1  # not marked: told next round


class FakeMacro:
    class config:  # noqa: N801
        quiet = timedelta(minutes=15)

    def __init__(self, events: list[Any], coverage: str = "full") -> None:
        self._events, self._coverage = events, coverage

    def coverage(self, start: datetime, end: datetime) -> str:
        return self._coverage

    def events(self, start: datetime, end: datetime) -> list[Any]:
        return self._events


def test_news_rule_blocks_around_releases_and_when_unknown() -> None:
    now = datetime(2026, 10, 6, 12, 25, tzinfo=UTC)

    class Ev:
        title = "CPI m/m"
        at = now + timedelta(minutes=5)

    assert "nicht prüfbar" in (news_rule(None)(now) or "")  # no calendar: no new positions
    assert news_rule(FakeMacro([]))(now) is None
    assert "CPI" in (news_rule(FakeMacro([Ev()]))(now) or "")
    assert "nicht prüfbar" in (news_rule(FakeMacro([], coverage="partial"))(now) or "")


@pytest.mark.parametrize(
    ("sentence", "tool", "args"),
    [
        ("Paper Long BTC Stop 61.000 Ziel 64.000", "trading.paper_open",
         {"market": "BTC", "side": "long", "stop": "61000", "target": "64000"}),
        ("Ace, Paper-Long ETH, Stop 2.600,5, Ziel 2900", "trading.paper_open",
         {"market": "ETH", "side": "long", "stop": "2600.5", "target": "2900"}),
        ("Paper Long BTC Stop 61000", "trading.paper_open",
         {"market": "BTC", "side": "long", "stop": "61000"}),
        ("Schließ den Paper-Trade BTC", "trading.paper_close", {"market": "BTC"}),
        ("Paper Long Solana Stop 98,5 Ziel 130", "trading.paper_open",
         {"market": "SOLANA", "side": "long", "stop": "98.5", "target": "130"}),
        ("Paper Long DOGE Stop 0,08 Ziel 0,1", "trading.paper_open",
         {"market": "DOGE", "side": "long", "stop": "0.08", "target": "0.1"}),
        ("Paper Long DOGE Stop 0.080 Ziel 0.100", "trading.paper_open",
         {"market": "DOGE", "side": "long", "stop": "0.080", "target": "0.100"}),
        ("Schließ den Paper-Trade XRP", "trading.paper_close", {"market": "XRP"}),
        ("Paper Long Binance Coin Stop 500 Ziel 600", "trading.paper_open",
         {"market": "BINANCE COIN", "side": "long", "stop": "500", "target": "600"}),
        ("Schließ den Paper-Trade Doge Coin", "trading.paper_close", {"market": "DOGE COIN"}),
        ("Zeig mir das Trading", "trading.show_window", {}),
    ],
)  # fmt: skip
def test_reflex(sentence: str, tool: str, args: dict[str, Any]) -> None:
    call = parse(sentence)
    assert call is not None and (call.tool, call.args) == (tool, args)


def test_reflex_leaves_other_sentences() -> None:
    for sentence in ("Kauf BTC für 1000 Euro", "Paper Long BTC", "Long BTC Stop 61000", "Zeig mir den Shop"):
        assert parse(sentence) is None, sentence
    assert parse("Paper Long PEPE Stop 1") is None  # not a market Ace trades: never guessed


def test_every_name_the_tool_knows_is_heard_by_the_reflex() -> None:
    from ace_core.trading import MARKET_NAMES

    for name, symbol in MARKET_NAMES.items():
        call = parse(f"Paper Long {name.title()} Stop 1")
        assert call is not None, name
        assert trading_tools._market(call.args["market"]) == symbol, name


def test_the_trading_day_has_25_hours_in_autumn() -> None:
    """Codex 2026-10-12: start + 24 h missed the last Berlin hour of 25 Oct 2026 — the daily limits too."""
    from ace_core.trading import berlin_day

    start, end = berlin_day(datetime(2026, 10, 25, 22, 30, tzinfo=UTC))  # 23:30 Berlin (CET)
    assert start == datetime(2026, 10, 24, 22, 0, tzinfo=UTC)  # midnight CEST
    assert end == datetime(2026, 10, 25, 23, 0, tzinfo=UTC)  # next midnight CET: 25 hours
    start, end = berlin_day(datetime(2026, 3, 29, 12, 0, tzinfo=UTC))  # spring: 23 hours
    assert end - start == timedelta(hours=23)


def test_market_names_map_to_the_fixed_symbols_only() -> None:
    """Noah 2026-10-12: „alles traden, was Sinn macht“ — tickers and names, nothing free-form."""
    from ace_core.trading import SYMBOLS, TICKS

    assert trading_tools._market("Solana") == "SOL/USDT"
    assert trading_tools._market(" doge ") == "DOGE/USDT"
    assert trading_tools._market("Binance  Coin") == "BNB/USDT"
    assert trading_tools._market("PEPE") is None and trading_tools._market("BTCUSDT") is None
    assert set(TICKS) == set(SYMBOLS)  # every market rounds to its own exchange tick


def test_the_real_config_trades_all_liquid_markets_under_one_set_of_limits() -> None:
    from ace_core.trading import SYMBOLS

    config = load_trading_config(Path(__file__).resolve().parents[2] / "config" / "trading.yaml")
    assert set(config.allowlist) | set(config.arena_extra) == set(SYMBOLS)
    assert len(config.allowlist) == 42 and len(config.arena_extra) == 12
    assert {"ZRO/USDT", "RENDER/USDT", "POL/USDT"} <= set(config.arena_extra)
    assert "TRUMP/USDT" in config.arena_extra and "TRUMP/USDT" not in config.allowlist  # no 2-year backtest
    assert config.stage == "paper" and config.live_enabled is False
    assert config.max_trades_per_day == 100
    assert config.session is None and config.spot_only is False


def test_noah_24_11_the_news_rule_blocks_only_before_the_release() -> None:
    """Noah 24.11.: „keine Sperre, die ihn von sinnvollen Trades abhält“ — before the number nobody knows it
    (blocked), once it is out Ace may trade on it."""
    from types import SimpleNamespace

    from ace_desktop.trading_view import news_rule

    release = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
    event = SimpleNamespace(title="CPI m/m", at=release)

    class Macro:
        config = SimpleNamespace(quiet=timedelta(minutes=15))

        def coverage(self, start: datetime, end: datetime) -> str:
            return "full"

        def events(self, start: datetime, end: datetime) -> list[Any]:
            return [event] if start <= release < end else []

    block = news_rule(Macro())
    assert block(release - timedelta(minutes=16)) is None
    assert "CPI" in (block(release - timedelta(minutes=15)) or "")
    assert "CPI" in (block(release) or "")  # the release minute itself: the number may not be out yet
    assert block(release + timedelta(seconds=1)) is None  # after it: free to trade the surprise
    assert block(release + timedelta(minutes=10)) is None


def test_noah_25_11_a_notice_the_server_already_sent_is_never_told_twice() -> None:
    """„Server bewacht“: before a paper notice the PC asks the core; what the core sent by Telegram while the
    PC was off is only marked as told here — the rest is told and reported back."""
    from types import SimpleNamespace

    told_server = SimpleNamespace(id="aaaaaaaaaaaa", state="closed")
    mine = SimpleNamespace(id="bbbbbbbbbbbb", state="open")

    class Desk:
        marked: list[str] = []

        def watch(self, allowed: Any) -> list[Any]:
            return []

        def notices(self) -> list[Any]:
            return [(told_server, "zu"), (mine, "auf")]

        def mark_announced(self, trade: Any) -> None:
            self.marked.append(trade.id)

    class Duties:
        linked = True
        asked: list[Any] = []
        reported: list[Any] = []

        async def ask_many(self, kind: str, keys: list[str], *, wait_s: float, stop: Any) -> dict[str, bool]:
            self.asked.append((kind, keys))
            return {"aaaaaaaaaaaa:2": False, "bbbbbbbbbbbb:1": True}

        def report(self, kind: str, key: str) -> None:
            self.reported.append((kind, key))

    said: list[str] = []

    async def send(text: str) -> None:
        said.append(text)

    desk, duties = Desk(), Duties()
    kill = SimpleNamespace(is_set=lambda: False)
    asyncio.run(PaperClock(desk, [send], killswitch=kill, duties=duties).round())
    assert said == ["auf"]
    assert desk.marked == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]
    assert duties.asked == [("paper", ["aaaaaaaaaaaa:2", "bbbbbbbbbbbb:1"])]
    assert duties.reported == [("paper", "bbbbbbbbbbbb:1")]


def test_codex_14_05_a_waiting_limit_order_may_not_live_into_the_news_window() -> None:
    """A 4h limit order placed in a quiet hour could fill a minute before the number: the rule holds for
    every moment it may still fill — [now, until + quiet]."""
    from types import SimpleNamespace

    release = datetime(2026, 11, 25, 13, 30, tzinfo=UTC)
    event = SimpleNamespace(title="CPI m/m", at=release)
    windows: list[tuple[datetime, datetime]] = []

    class Macro:
        config = SimpleNamespace(quiet=timedelta(minutes=15))

        def coverage(self, start: datetime, end: datetime) -> str:
            windows.append((start, end))
            return "full"

        def events(self, start: datetime, end: datetime) -> list[Any]:
            return [event] if start <= release < end else []

    block = news_rule(Macro())
    placed = release - timedelta(hours=3)
    assert block(placed) is None  # a market order now: quiet
    said = block(placed, placed + timedelta(hours=4)) or ""
    assert "CPI" in said and "14:30 Uhr" in said and "gültig bis" in said  # Berlin time (UTC+1)
    assert windows[-1][1] > placed + timedelta(hours=4, minutes=15)  # the calendar must cover it all
    # ends 16 min before the number: it can never fill inside the window
    assert block(placed, release - timedelta(minutes=16)) is None
    assert "CPI" in (block(placed, release - timedelta(minutes=15)) or "")
    assert block(release + timedelta(seconds=1), release + timedelta(hours=4)) is None
    assert "nicht prüfbar" in (news_rule(None)(placed, placed + timedelta(hours=1)) or "")


def test_noah_27_11_one_bad_item_never_empties_the_trading_window() -> None:
    """Live 27.11.: Ace-OS showed only „Fehler in Trading (Paper)“ — signal ids like
    „volume_breakout|NEAR/USDT|2026-…“ and a note past 500 characters; one bad item drops the whole window.
    Every item now fits Ace-OS' list schema (windows/schemas.ts), whoever built it."""
    import re
    from types import SimpleNamespace

    from ace_desktop.trading_view import TradingDesk, _fit

    ident = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

    class Scanner:
        def items(self) -> list[dict[str, Any]]:
            return [
                {"id": "signal-volume_breakout|NEAR/USDT|2026-11-25T20:00:00.000Z", "title": "Signal",
                 "detail": "x" * 900, "chip": {"label": "beobachtet und noch viel mehr Text dahinter"}},
                {"id": "signal-volume_breakout|NEAR-USDT|2026-11-25T20:00:00.000Z", "title": "Zweites"},
                {"id": "|||", "title": "", "detail": "😀" * 400},
            ]  # fmt: skip

    paper = SimpleNamespace()
    desk = TradingDesk(paper, lambda: None, scanner=Scanner())
    import ace_desktop.trading_view as tv

    original = tv.window
    account = {"data": {"items": [{"id": "konto", "title": "Konto"}]}, "actions": []}
    tv.window = lambda _paper, _config: account
    try:
        items = desk.window()["data"]["items"]
    finally:
        tv.window = original
    ids = [i["id"] for i in items]
    assert all(ident.match(i) for i in ids) and len(set(ids)) == len(ids)  # valid AND still unique
    for item in items:
        assert 1 <= len(item["title"].encode("utf-16-le")) // 2 <= 200
        assert len(item.get("detail", "").encode("utf-16-le")) // 2 <= 500  # JS length: an emoji counts 2
        if "chip" in item:
            assert 1 <= len(item["chip"]["label"]) <= 40
    assert _fit([{"title": "ok"}]) == [{"title": "ok"}]  # an item without id keeps none
