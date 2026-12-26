"""M6g stage 1 (PLAN §14): Noah's rules in code, paper fills on live prices, journal — and no live order."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from ace_core.official import SourceError
from ace_core.trading import (
    ARENA_WALK_TTL,
    MAX_RISK_PCT,
    Market,
    Order,
    PaperDesk,
    TradingError,
    TradingRefused,
    live_progress,
    load_trading_config,
    risk_tier,
    tiered,
)
from ace_kernel.clock import from_wire
from ace_kernel.db import Database

CONFIG = Path(__file__).resolve().parents[2] / "config"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 10, 6, 10, 30, tzinfo=UTC)  # 12:30 Berlin, inside the session

    def __call__(self) -> datetime:
        return self.now


class Kill:
    on = False

    def ensure_allowed(self) -> None:
        if self.on:
            raise RuntimeError("Not-Aus")


class Feed:
    """Public endpoints as fakes: price per exchange + 1-minute candles."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.binance = Decimal("62000")
        self.bybit = Decimal("62010")
        self.candles: list[tuple[datetime, str, str]] = []  # 1-minute (open time, high, low)
        self.seconds: list[tuple[datetime, str, str]] = []  # 1-second
        self.closes: dict[datetime, str] = {}  # a 1-minute candle's close (the time stop's price)
        # its open; unset = the side that never gaps a long's stop (the high) — a short test sets
        # ``default_open = "low"``. A real exchange always sends a real open (Codex 37.08 refuses "0").
        self.opens: dict[datetime, str] = {}
        self.default_open = "high"
        self.down = False
        self.on_quote: Any = None
        self.on_klines: Any = None

    def __call__(self, url: str, *, timeout_s: float = 10.0) -> bytes:
        if self.down:
            raise SourceError("down")
        if "ticker/price" in url:
            if self.on_quote is not None:
                self.on_quote()
            return json.dumps({"symbol": "BTCUSDT", "price": str(self.binance)}).encode()
        if "category=spot" in url:
            return json.dumps({"result": {"list": [{"lastPrice": str(self.bybit)}]}}).encode()
        if "category=linear" in url:
            return json.dumps(
                {"result": {"list": [{"fundingRate": "0.0001", "openInterestValue": "5e9"}]}}
            ).encode()
        if "klines" in url:
            if self.on_klines is not None:
                self.on_klines()
            source = self.seconds if "interval=1s" in url else self.candles
            query = dict(part.split("=") for part in url.split("?")[1].split("&"))
            start, limit = int(query["startTime"]), int(query["limit"])
            rows = [
                [
                    int(t.timestamp() * 1000),
                    self.opens.get(t, h if self.default_open == "high" else lo),
                    h,
                    lo,
                    self.closes.get(t, self.opens.get(t, h if self.default_open == "high" else lo)),
                ]
                for t, h, lo in source
                if int(t.timestamp() * 1000) >= start
            ]
            return json.dumps(rows[:limit]).encode()
        raise AssertionError(url)


@pytest.fixture
def setup(tmp_path: Path) -> Any:
    clock = Clock()
    feed = Feed(clock)
    config = replace(
        load_trading_config(CONFIG / "trading.yaml"),
        paper_start=Decimal(10000),
        max_position_pct=Decimal(100),
    )
    state = {"config": config, "news": None}
    kill = Kill()
    desk = PaperDesk(
        db=Database(tmp_path / "t.db"), config=lambda: state["config"], market=Market(feed, clock),
        killswitch=kill, news_block=lambda *_: state["news"], clock=clock,
    )  # fmt: skip

    class S:
        pass

    s = S()
    s.clock, s.feed, s.desk, s.state, s.kill = clock, feed, desk, state, kill  # type: ignore[attr-defined]
    return s


LONG = Order("BTC/USDT", "long", stop=Decimal("61000"), target=Decimal("64000"))
SLIP = load_trading_config(CONFIG / "trading.yaml").slippage_pct / 100
STOP_FILL = Decimal("61000") * (1 - SLIP)


def _closed(desk: PaperDesk, pnls: list[str]) -> None:
    with desk._db.transaction() as conn:
        for i, pnl in enumerate(pnls):
            conn.execute(
                "INSERT INTO paper_trades (id, symbol, side, qty, entry, stop, risk, fee, opened_at,"
                " checked_until, state, source, quotes, pnl, result_r, closed_at) VALUES"
                " (?, 'ETH/USDT', 'long', '1', '1', '0.5', '1', '0', ?, '', 'closed', 'scanner', '[]',"
                " ?, '0', ?)",
                (f"c{i:04d}", f"2026-10-0{1 + i // 100}T00:{i % 60:02d}:00Z", pnl,
                 f"2026-10-0{1 + i // 100}T{i // 60:02d}:{i % 60:02d}:30Z"),
            )  # fmt: skip


@pytest.mark.parametrize(
    ("pnls", "base", "expected"),
    [
        ([], "1", "1"),  # no record: the guard
        (["30", "-10"] * 24, "1", "1"),  # PF 3, but only 48 trades
        (["30", "-10"] * 25, "1", "2"),  # 50 trades, PF 3, no drawdown → tier 2
        (["30", "-10"] * 75, "1", "5"),  # 150 trades → tier 3
        # start 10,000 + 100 × 600 = peak 70,000 (PF stays high); then losses = only the drawdown changes
        (["600"] * 100 + ["-1000"] * 5, "1", "2"),  # 105 trades, drawdown 7.1 % < 10 % → tier 2
        (["600"] * 100 + ["-1000"] * 14, "1", "1"),  # drawdown 20 %: down to the guard at once
        (["600"] * 150 + ["-1000"] * 5, "1", "5"),  # 155 trades, peak 100,000, drawdown 5 % → tier 3
        (["600"] * 150 + ["-1000"] * 12, "1", "5"),  # drawdown 12 % < 15 %: tier 3 holds
        (["600"] * 150 + ["-1000"] * 18, "1", "1"),  # drawdown 18 %: past both limits → the guard
        (["30", "-18"] * 75, "1", "2"),  # 150 trades but PF 1.67 < 1.8 → tier 2 only
        (["10", "-10"] * 75, "1", "1"),  # PF 1: never more
        (["30", "-10"] * 75, "20", "5"),  # a config never lifts an earned tier (Codex r1) …
        ([], "20", "1"),  # … nor the guard: without a record never above 1 %
        ([], "0.5", "0.5"),  # trading.yaml may set the guard lower
    ],
)
def test_risk_tiers_grow_with_proven_profit_and_fall_at_once(
    pnls: list[str], base: str, expected: str
) -> None:
    """Noah 21.11.: „1 % ist erstmal dafür da, dass er nicht alles wegballert … sehr viel profitabler → 5 oder
    10 %“ — never above MAX_RISK_PCT."""
    risk = risk_tier([Decimal(p) for p in pnls], Decimal(10000), Decimal(base))
    assert risk == Decimal(expected)
    assert MAX_RISK_PCT == Decimal(10)


def test_the_gate_sizes_with_the_tier_and_the_daily_stop_grows(setup: Any) -> None:
    _closed(setup.desk, ["30", "-10"] * 25)  # tier 2
    assert setup.desk.risk_now() == Decimal(2)
    trade = setup.desk.open(LONG)
    assert trade.risk > Decimal("101")  # more than 1 % of 10,500 (spot cash caps the rest)
    tier = tiered(setup.state["config"], [Decimal(p) for p in ["30", "-10"] * 25])
    assert tier.risk_pct == Decimal(2) and tier.daily_loss_pct == Decimal(6)
    guard = tiered(replace(setup.state["config"], daily_loss_pct=Decimal(10)), [])
    assert guard.risk_pct == Decimal(1) and guard.daily_loss_pct == Decimal(3)  # 3 × risk on every path


def test_size_is_computed_from_one_percent(setup: Any) -> None:
    trade = setup.desk.open(LONG)
    # 1 % of 10,000 = 100 USDT risk; one unit risks the distance to the SLIPPED stop fill (61,000 − 0.02 % =
    # 60,987.8 → 1,012.2) + fees in and out (0.1 % of 62,000 + 60,987.8) = 1,135.19 (Codex 37.06)
    assert trade.qty == Decimal("0.08809") and trade.entry == Decimal("62000")
    assert Decimal("99.9") < trade.risk <= Decimal("100")  # the loss at the stop, fees included
    assert trade.state == "open" and setup.desk.open_trades()[0].id == trade.id


@pytest.mark.parametrize(
    ("order", "why"),
    [
        (Order("PEPE/USDT", "long", Decimal("1")), "nicht auf der Liste"),
        (Order("BTC/USDT", "short", Decimal("63000")), "kein Short"),
        (Order("BTC/USDT", "long", Decimal("63000")), "Stop muss unter"),
        (Order("BTC/USDT", "long", Decimal("61000"), Decimal("62500")), "Chance/Risiko nach Gebühren"),
        (Order("BTC/USDT", "long", Decimal("61000")), "Ziel fehlt"),
        (Order("BTC/USDT", "long", Decimal("61000"), Decimal("63650")), "Chance/Risiko nach Gebühren"),
        (Order("BTC/USDT", "long", Decimal("61000"), Decimal("60000")), "falschen Seite"),
    ],
)
def test_the_gate_refuses_what_breaks_noahs_rules(setup: Any, order: Order, why: str) -> None:
    setup.state["config"] = replace(setup.state["config"], spot_only=True)
    with pytest.raises(TradingRefused, match=why):
        setup.desk.open(order)
    assert setup.desk.open_trades() == []


def test_session_news_rule_averaging_and_daily_limits(setup: Any) -> None:
    s = setup
    s.state["config"] = replace(s.state["config"], session=(time(10, 0), time(19, 0)))
    s.clock.now = datetime(2026, 10, 6, 18, 0, tzinfo=UTC)  # 20:00 Berlin
    with pytest.raises(TradingRefused, match="Handelszeit"):
        s.desk.open(LONG)
    s.clock.now = datetime(2026, 10, 6, 10, 30, tzinfo=UTC)
    s.state["news"] = "News-Regel: CPI in 10 min — keine neue Position."
    with pytest.raises(TradingRefused, match="CPI"):
        s.desk.open(LONG)
    s.state["news"] = None
    s.desk.open(LONG)
    with pytest.raises(TradingRefused, match="kein Nachkaufen"):
        s.desk.open(LONG)
    s.state["config"] = replace(s.state["config"], max_trades_per_day=1)
    with pytest.raises(TradingRefused, match="Maximum 1"):
        s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))


def test_parallel_orders_never_exceed_the_daily_maximum(setup: Any) -> None:
    s = setup
    s.state["config"] = replace(s.state["config"], max_trades_per_day=2, allowlist=("BTC/USDT", "ETH/USDT"))
    results: list[str] = []

    def go(symbol: str) -> None:
        try:
            s.desk.open(Order(symbol, "long", Decimal("61000"), Decimal("64000")))
            results.append("ok")
        except TradingRefused:
            results.append("no")

    threads = [threading.Thread(target=go, args=(sym,)) for sym in ("BTC/USDT", "ETH/USDT") * 3]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 2


def test_target_and_stop_from_closed_candles_worst_case_first(setup: Any) -> None:
    s = setup
    trade = s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [(t0, "62500", "61900"), (t0 + timedelta(minutes=1), "64100", "61800")]
    s.clock.now = t0 + timedelta(minutes=3)
    closed = s.desk.watch()
    assert [c.exit_reason for c in closed] == ["Ziel"] and closed[0].exit == Decimal("64000")
    qty = trade.qty
    fee_in = (qty * 62000 / 1000).quantize(Decimal("0.0001"))
    expected = (qty * 2000 - fee_in - qty * 64000 * Decimal("0.0008")).quantize(Decimal("0.0001"))
    assert closed[0].pnl == expected and closed[0].result_r == (expected / trade.risk).quantize(
        Decimal("0.01")
    )
    assert s.desk.equity() == Decimal(10000) + expected
    s.clock.now += timedelta(hours=1)
    second = s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))
    t1 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [(t1, "64500", "60500")]  # both in one minute → the stop counts (worst case)
    s.clock.now = t1 + timedelta(minutes=2)
    assert [(c.id, c.exit_reason) for c in s.desk.watch()] == [(second.id, "Stop")]
    with pytest.raises(TradingRefused, match="Revenge"):
        s.desk.open(LONG)  # a loss → cool-down
    assert trade.id != second.id


def test_a_gap_below_the_stop_fills_at_the_open_like_the_backtest(setup: Any) -> None:
    """22.11.: the backtest books min(stop, open) — a minute that opened under the stop is not the stop."""
    s = setup
    trade = s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [(t0, "62100", "61900"), (t0 + timedelta(minutes=1), "60600", "60300")]
    s.feed.opens = {t0: "62000", t0 + timedelta(minutes=1): "60500"}  # opened 500 under the 61,000 stop
    s.clock.now = t0 + timedelta(minutes=3)
    [closed] = s.desk.watch()
    assert closed.id == trade.id and closed.exit_reason == "Stop"
    assert closed.exit == (Decimal("60500") * (1 - SLIP)).quantize(Decimal("0.00000001"))


def test_a_stop_touched_from_above_fills_at_the_stop(setup: Any) -> None:
    s = setup
    trade = s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles, s.feed.opens = [(t0, "62100", "60900")], {t0: "61900"}  # opened above the stop
    s.clock.now = t0 + timedelta(minutes=2)
    [stopped] = s.desk.watch()
    assert stopped.id == trade.id and stopped.exit == (Decimal("61000") * (1 - SLIP)).quantize(
        Decimal("0.00000001")
    )


def test_unclear_price_means_no_fill(setup: Any) -> None:
    setup.feed.bybit = Decimal("63000")  # 1.6 % apart
    with pytest.raises(TradingError, match="unklar"):
        setup.desk.open(LONG)
    setup.feed.down = True
    with pytest.raises(TradingError, match="nicht verfügbar"):
        setup.desk.open(LONG)
    assert setup.desk.open_trades() == []


def test_live_order_without_flag_is_blocked(setup: Any) -> None:
    """Acceptance M6g: Live-Order ohne Flag → blockiert."""
    with pytest.raises(TradingRefused, match="gesperrt"):
        setup.desk.live_order(LONG)
    setup.state["config"] = replace(setup.state["config"], live_enabled=True)  # flag but stage paper
    with pytest.raises(TradingRefused, match="gesperrt"):
        setup.desk.live_order(LONG)
    setup.state["config"] = replace(setup.state["config"], live_enabled=True, stage="live")
    with pytest.raises(TradingRefused, match="Kriterien"):
        setup.desk.live_order(LONG)


def test_trade_desk_import_and_stage3_progress(setup: Any) -> None:
    export = [
        {"id": 1, "datetime": "2026-09-01T10:00", "asset": "BTC", "direction": "Long", "setup": "VWAP",
         "entry": 60000, "stop": 59000, "tp": 62000, "resultR": 2, "ruleHeld": True, "screenshot": "data:…"},
        {"id": 2, "datetime": "2026-09-02T10:00", "asset": "BTC", "direction": "Long", "setup": "VWAP",
         "entry": 60000, "stop": 59000, "resultR": -1, "ruleHeld": False},
        {"id": 3, "datetime": "2026-09-03T10:00", "asset": "ETH", "direction": "Long", "setup": "VWAP",
         "entry": 3000, "stop": 2950, "resultR": "1.5", "ruleHeld": True},
        "kaputt",
    ]  # fmt: skip
    assert setup.desk.import_trade_desk(json.dumps(export)) == (3, 1)
    assert setup.desk.import_trade_desk(json.dumps(export)) == (0, 1)  # no duplicates
    stats = setup.desk.journal_stats()
    assert stats["trades"] == 3 and stats["profit_factor"] == Decimal("3.5")
    assert round(stats["rule_adherence_pct"]) == 67
    progress = {label: ok for label, ok, _ in live_progress(stats)}
    unknown = [
        {"id": 100 + i, "datetime": f"2026-09-10T{i % 24:02d}:00", "asset": "SOL", "direction": "short",
         "entry": 150 + i, "stop": 155 + i, "resultR": 1}
        for i in range(10)
    ]  # fmt: skip
    setup.desk.import_trade_desk(json.dumps(unknown))  # no "ruleHeld": counts as NOT held (Codex M6g)
    assert round(setup.desk.journal_stats()["rule_adherence_pct"]) == 15  # 2 of 13
    assert not progress["≥ 100 Trades"] and progress["Profit-Faktor > 1.5"]
    with pytest.raises(TradingError):
        setup.desk.import_trade_desk("{}")


def test_announcements_once_per_open_and_close(setup: Any) -> None:
    s = setup
    trade = s.desk.open(LONG)
    assert [t.id for t in s.desk.unannounced()] == [trade.id]
    s.desk.mark_announced(s.desk.unannounced()[0])
    assert s.desk.unannounced() == []
    s.desk.close_now(trade.id)
    closed = s.desk.unannounced()
    assert len(closed) == 1 and closed[0].state == "closed"
    s.desk.mark_announced(closed[0])
    assert s.desk.unannounced() == []


def test_broken_config_stops_trading(tmp_path: Path) -> None:
    for text in ("version: 1\nstage: yolo\n", "version: 1\nstage: paper\nlive_enabled: 'ja'\n", "- x\n"):
        (tmp_path / "t.yaml").write_text(text, "utf-8")
        with pytest.raises(ValueError):
            load_trading_config(tmp_path / "t.yaml")


def test_open_trades_commit_their_cash(setup: Any) -> None:
    s = setup
    _closed(s.desk, ["30", "-10"] * 25)
    first = s.desk.open(LONG)
    assert first.qty * first.entry * Decimal("1.001") <= Decimal(10500)  # spot: capped by the cash
    with pytest.raises(TradingRefused, match="Kein freies Kapital"):
        s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))  # the cash is in BTC


def test_kill_switch_during_the_quote_books_nothing(setup: Any) -> None:
    s = setup

    def stop() -> None:
        s.kill.on = True

    s.feed.on_quote = stop
    with pytest.raises(RuntimeError, match="Not-Aus"):
        s.desk.open(LONG)
    assert s.desk.recent() == []


def test_prices_before_the_fill_never_close_a_trade(setup: Any) -> None:
    s = setup
    s.clock.now = datetime(2026, 10, 6, 10, 30, 30, tzinfo=UTC)  # filled mid-minute
    trade = s.desk.open(LONG)
    minute = datetime(2026, 10, 6, 10, 30, tzinfo=UTC)
    s.feed.candles = [(minute, "62100", "60000")]  # the 10:30 minute dipped below the stop — BEFORE the fill
    s.feed.seconds = [(minute + timedelta(seconds=30 + i), "62050", "61950") for i in range(30)]
    s.clock.now = datetime(2026, 10, 6, 10, 31, 30, tzinfo=UTC)
    assert s.desk.watch() == [] and s.desk.open_trades()[0].id == trade.id
    s.feed.candles = [(minute, "62100", "60000"), (minute + timedelta(minutes=1), "62000", "60900")]
    s.clock.now = datetime(2026, 10, 6, 10, 32, 30, tzinfo=UTC)
    assert [c.exit_reason for c in s.desk.watch()] == ["Stop"]  # after the fill it counts


def test_manual_close_respects_a_stop_already_hit(setup: Any) -> None:
    s = setup
    trade = s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [(t0, "62000", "60500")]  # the stop was hit, then the price recovered to 62,000
    s.clock.now = t0 + timedelta(minutes=5)
    closed = s.desk.close_now(trade.id)
    assert closed.exit_reason == "Stop" and closed.exit == STOP_FILL


def test_missing_history_blocks_manual_close_and_new_entries(setup: Any) -> None:
    s = setup
    trade = s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [(t0, "62000", "61900"), (t0 + timedelta(minutes=2), "62000", "61900")]  # 10:31 missing
    s.clock.now = t0 + timedelta(minutes=5)
    with pytest.raises(TradingError, match="fehlt"):
        s.desk.close_now(trade.id)
    with pytest.raises(TradingRefused, match="nicht prüfbar"):
        s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))


def test_a_stop_hit_before_a_new_entry_counts_for_the_cooldown(setup: Any) -> None:
    s = setup
    s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.candles = [(t0, "62000", "60900")]  # BTC stopped out — the watcher has not run yet
    s.clock.now = t0 + timedelta(minutes=1, seconds=10)
    with pytest.raises(TradingRefused, match="Revenge"):
        s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))


def test_a_minute_finishing_during_the_quote_still_counts(setup: Any) -> None:
    """Codex M6g round 3: the stop hit in the minute that finished while the price was fetched."""
    s = setup
    trade = s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.clock.now = t0 + timedelta(seconds=59)  # the 10:30 minute is not finished yet

    quiet = [(t0 + timedelta(seconds=i), "62050", "61950") for i in range(59)]
    s.feed.seconds = [*quiet, (t0 + timedelta(seconds=59), "62000", "60900")]  # the stop in second :59

    def cross_the_minute() -> None:
        s.clock.now = t0 + timedelta(minutes=1, seconds=2)
        s.feed.candles = [(t0, "62000", "60900")]  # 10:30 finished: it touched the stop

    s.feed.on_quote = cross_the_minute
    closed = s.desk.close_now(trade.id)
    assert closed.exit_reason == "Stop" and closed.exit == STOP_FILL


def test_a_minute_finishing_during_the_entry_quote_triggers_the_cooldown(setup: Any) -> None:
    s = setup
    s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.clock.now = t0 + timedelta(seconds=59)

    quiet = [(t0 + timedelta(seconds=i), "62050", "61950") for i in range(59)]
    s.feed.seconds = [*quiet, (t0 + timedelta(seconds=59), "62000", "60900")]

    def cross_the_minute() -> None:
        s.clock.now = t0 + timedelta(minutes=1, seconds=2)
        s.feed.candles = [(t0, "62000", "60900")]

    s.feed.on_quote = cross_the_minute
    with pytest.raises(TradingRefused, match="Revenge"):
        s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))


def test_nothing_after_the_manual_fill_counts(setup: Any) -> None:
    """Codex M6g round 4: time moves on during the post-quote candle fetch."""
    s = setup
    s.clock.now = datetime(2026, 10, 6, 10, 30, 10, tzinfo=UTC)
    trade = s.desk.open(LONG)
    minute = datetime(2026, 10, 6, 10, 30, tzinfo=UTC)
    s.clock.now = minute + timedelta(seconds=21)
    s.feed.seconds = [(minute + timedelta(seconds=10 + i), "62050", "61950") for i in range(15)]
    s.feed.seconds[12] = (
        minute + timedelta(seconds=22),
        "62000",
        "60500",
    )  # the stop at :22 — after the fill
    calls = {"n": 0}

    def slow() -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # the candle fetch AFTER the quote takes a few seconds
            s.clock.now = minute + timedelta(seconds=25)

    s.feed.on_klines = slow
    closed = s.desk.close_now(trade.id)
    assert closed.exit_reason == "von Hand"


def test_one_lock_for_every_desk() -> None:
    from ace_core import trading

    a = trading.PaperDesk.__init__.__code__.co_names
    assert "_TRADING_LOCK" in a  # tool, HUD and watcher desks share it


def _stop_at_ten_seconds(s: Any) -> datetime:
    """Opened at exactly 10:30:00; the stop is touched at 10:30:10, then the price recovers."""
    minute = datetime(2026, 10, 6, 10, 30, tzinfo=UTC)
    s.feed.seconds = [(minute + timedelta(seconds=i), "62050", "61950") for i in range(25)]
    s.feed.seconds[10] = (minute + timedelta(seconds=10), "62000", "60900")
    s.clock.now = minute + timedelta(seconds=21)
    return minute


def test_a_stop_inside_the_current_minute_counts_for_a_manual_close(setup: Any) -> None:
    s = setup
    trade = s.desk.open(LONG)  # at 10:30:00 sharp
    _stop_at_ten_seconds(s)
    closed = s.desk.close_now(trade.id)
    assert closed.exit_reason == "Stop" and closed.exit == STOP_FILL


def test_a_stop_inside_the_current_minute_triggers_the_cooldown(setup: Any) -> None:
    s = setup
    s.desk.open(LONG)
    _stop_at_ten_seconds(s)
    with pytest.raises(TradingRefused, match="Revenge"):
        s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))


def _stop_after_minutes(s: Any) -> None:
    """Open 10:30:00; quiet 10:30 and 10:31 minutes; the stop at 10:32:02, then recovery; the quote of the
    manual close (or the new entry) finishes at 10:32:05."""
    t0 = datetime(2026, 10, 6, 10, 30, tzinfo=UTC)
    s.feed.candles = [(t0, "62050", "61950"), (t0 + timedelta(minutes=1), "62050", "61950")]
    t1, t2 = t0 + timedelta(minutes=1), t0 + timedelta(minutes=2)
    current = [(t1 + timedelta(seconds=i), "62050", "61950") for i in range(60)]  # the minute running at :55
    after = [(t2 + timedelta(seconds=i), "62050", "61950") for i in range(10)]
    after[2] = (t2 + timedelta(seconds=2), "62000", "60900")
    s.feed.seconds = [*current, *after]
    s.clock.now = t0 + timedelta(minutes=1, seconds=55)

    def slow_quote() -> None:
        s.clock.now = t0 + timedelta(minutes=2, seconds=5)

    s.feed.on_quote = slow_quote


def test_seconds_after_the_minutes_count_for_a_manual_close(setup: Any) -> None:
    s = setup
    trade = s.desk.open(LONG)
    _stop_after_minutes(s)
    closed = s.desk.close_now(trade.id)
    assert closed.exit_reason == "Stop"


def test_seconds_after_the_minutes_count_for_the_cooldown(setup: Any) -> None:
    s = setup
    s.desk.open(LONG)
    _stop_after_minutes(s)
    with pytest.raises(TradingRefused, match="Revenge"):
        s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))


MAKER = Decimal("0.0008")


def test_a_limit_order_fills_only_when_the_price_trades_below_it(setup: Any) -> None:
    s = setup
    t0 = s.clock.now
    waiting = s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    assert waiting.state == "pending" and waiting.entry == Decimal("62000")
    with pytest.raises(TradingRefused, match="läuft schon"):
        s.desk.open(LONG)  # the waiting order holds its market
    s.feed.candles = [(t0, "62100", "62000")]  # only touched: a resting bid is not filled
    s.clock.now = t0 + timedelta(minutes=2)
    assert s.desk.watch() == [] and s.desk.open_trades()[0].state == "pending"
    s.feed.candles += [(t0 + timedelta(minutes=1), "64100", "61990")]  # filled — the target here never counts
    s.clock.now = t0 + timedelta(minutes=3)
    assert s.desk.watch() == [] and s.desk.open_trades()[0].state == "open"
    s.feed.candles += [(t0 + timedelta(minutes=2), "64000", "62500")]  # the target only touched
    # above the target, but still inside the hour the order filled in: unknown order there (Codex r1)
    s.feed.candles += [(t0 + timedelta(minutes=k), "64000.5", "62500") for k in range(3, 60)]
    s.clock.now = t0 + timedelta(minutes=61)
    assert s.desk.watch() == [] and s.desk.open_trades()[0].state == "open"
    s.feed.candles += [(t0 + timedelta(minutes=60), "64000.5", "62500")]  # the next hour: the target fills
    s.clock.now = t0 + timedelta(minutes=62)
    [closed] = s.desk.watch()
    qty = waiting.qty
    fee_in = (qty * 62000 * MAKER).quantize(Decimal("0.0001"))
    assert closed.exit_reason == "Ziel" and closed.pnl == (
        qty * 2000 - fee_in - qty * 64000 * MAKER
    ).quantize(Decimal("0.0001"))


def test_a_limit_order_that_never_fills_expires_and_frees_its_place(setup: Any) -> None:
    s = setup
    t0 = s.clock.now
    s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(minutes=2), source="scanner")
    s.feed.candles = [(t0, "62300", "62100"), (t0 + timedelta(minutes=1), "62400", "62200")]
    s.feed.candles += [(t0 + timedelta(minutes=k), "62400", "61500") for k in (2, 3, 4)]  # after it expired
    s.clock.now = t0 + timedelta(minutes=5)
    assert s.desk.watch() == [] and s.desk.open_trades() == []
    assert s.desk.recent()[0].state == "expired" and s.desk.equity() == Decimal(10000)
    assert s.desk.trades_today(s.clock.now) == 0
    s.state["config"] = replace(s.state["config"], max_trades_per_day=1)
    assert s.desk.open(LONG).state == "open"  # the expired order held no place among today's trades


def test_a_stop_in_the_fill_candle_closes_at_the_stop(setup: Any) -> None:
    s = setup
    t0 = s.clock.now
    s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    s.feed.candles = [(t0, "64500", "60900")]  # through the limit AND the stop: the worst case
    s.clock.now = t0 + timedelta(minutes=2)
    assert [c.exit_reason for c in s.desk.watch()] == ["Stop"]


def test_a_limit_above_the_live_price_fills_at_once_as_a_market_order(setup: Any) -> None:
    s = setup
    s.feed.binance, s.feed.bybit = Decimal("61900"), Decimal("61905")
    trade = s.desk.place_limit(LONG, Decimal("62000"), s.clock.now + timedelta(hours=1), source="scanner")
    # it takes liquidity: taker fee + the backtest's slippage
    assert trade.state == "open" and trade.entry == Decimal("61900") * (1 + SLIP)


def test_closing_a_waiting_limit_order_by_hand_cancels_it(setup: Any) -> None:
    s = setup
    waiting = s.desk.place_limit(LONG, Decimal("62000"), s.clock.now + timedelta(hours=1), source="scanner")
    s.feed.candles = []
    cancelled = s.desk.close_now(waiting.id)
    assert cancelled.state == "expired" and cancelled.exit_reason == "storniert" and cancelled.pnl is None
    assert s.desk.equity() == Decimal(10000)


SHORT = Order("BTC/USDT", "short", stop=Decimal("63000"), target=Decimal("60000"))


def test_a_short_limit_fills_only_when_the_price_trades_above_it(setup: Any) -> None:
    """Noah 24.11.: paper may short — a resting offer, the mirror image of the limit buy."""
    s = setup
    t0 = s.clock.now
    waiting = s.desk.place_limit(SHORT, Decimal("62000"), t0 + timedelta(hours=1), source="arena:claude")
    assert waiting.state == "pending" and waiting.side == "short"
    s.feed.candles = [(t0, "62000", "61500")]  # only touched from below: not filled
    s.clock.now = t0 + timedelta(minutes=2)
    assert s.desk.watch() == [] and s.desk.open_trades()[0].state == "pending"
    s.feed.candles += [(t0 + timedelta(minutes=1), "62010", "61800")]  # traded above: filled
    s.clock.now = t0 + timedelta(minutes=3)
    assert s.desk.watch() == [] and s.desk.open_trades()[0].state == "open"
    s.feed.candles += [(t0 + timedelta(minutes=k), "61000", "60500") for k in range(2, 60)]
    s.feed.candles += [(t0 + timedelta(minutes=60), "60800", "59990")]  # the next hour: under the target
    s.clock.now = t0 + timedelta(minutes=62)
    [closed] = s.desk.watch()
    qty = waiting.qty
    fee_in = (qty * 62000 * MAKER).quantize(Decimal("0.0001"))
    assert closed.exit_reason == "Ziel" and closed.pnl == (
        qty * 2000 - fee_in - qty * 60000 * MAKER
    ).quantize(Decimal("0.0001"))


def test_a_short_stop_closes_above_and_a_marketable_short_sells_lower(setup: Any) -> None:
    s = setup
    t0 = s.clock.now
    s.desk.place_limit(SHORT, Decimal("62000"), t0 + timedelta(hours=1), source="arena:claude")
    s.feed.candles = [(t0, "63100", "61000")]  # through the offer AND the stop: the worst case
    s.clock.now = t0 + timedelta(minutes=2)
    [closed] = s.desk.watch()
    assert closed.exit_reason == "Stop" and closed.pnl is not None and closed.pnl < 0
    s.feed.binance, s.feed.bybit = Decimal("62100"), Decimal("62105")  # over the offer: sold at once
    s.clock.now = t0 + timedelta(hours=2)  # after the pause that follows a loss
    other = Order("ETH/USDT", "short", stop=Decimal("63000"), target=Decimal("60000"))
    trade = s.desk.place_limit(other, Decimal("62000"), s.clock.now + timedelta(hours=1), source="x")
    assert trade.state == "open" and trade.entry == Decimal("62100") * (1 - SLIP)


def test_spot_only_still_refuses_a_short_limit(setup: Any) -> None:
    setup.state["config"] = replace(setup.state["config"], spot_only=True)
    with pytest.raises(TradingRefused, match="kein Short"):
        setup.desk.place_limit(SHORT, Decimal("62000"), setup.clock.now + timedelta(hours=1), source="x")


def test_the_maker_fee_can_never_exceed_the_taker_fee(tmp_path: Path) -> None:
    text = (CONFIG / "trading.yaml").read_text("utf-8").replace("maker_fee_pct: 0.08", "maker_fee_pct: 0.2")
    (tmp_path / "trading.yaml").write_text(text, "utf-8")
    with pytest.raises(ValueError, match="maker_fee_pct"):
        load_trading_config(tmp_path / "trading.yaml")
    assert load_trading_config(CONFIG / "trading.yaml").maker_fee_pct == Decimal("0.08")


def test_an_automatic_trade_closes_at_market_when_its_hours_are_up(setup: Any) -> None:
    """Noah 22.11.: 8 hours at most for the scanner's and the arena's trades; Noah's own trades never."""
    s = setup
    t0 = s.clock.now
    s.feed.binance, s.feed.bybit = Decimal("61900"), Decimal("61905")  # under the limit: filled at once
    held = s.desk.place_limit(
        LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner", hold=timedelta(hours=8)
    )
    own = s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))
    calm = [(t0 + timedelta(minutes=k), "62500", "61500") for k in range(8 * 60 + 5)]
    s.feed.candles = calm
    s.clock.now = t0 + timedelta(hours=7, minutes=59)
    assert s.desk.watch() == []
    [row] = s.desk._db.query("SELECT hold_until FROM paper_trades WHERE id=?", (held.id,))
    deadline = from_wire(row["hold_until"])
    s.clock.now = deadline + timedelta(hours=6)
    s.feed.binance, s.feed.bybit = Decimal("65000"), Decimal("65005")
    s.feed.candles = [c for c in calm if c[0] != deadline - timedelta(minutes=1)]  # that minute missing
    assert s.desk.watch() == []  # no price for the deadline yet: never the late live price, tried again
    s.feed.candles = calm
    s.feed.closes[deadline - timedelta(minutes=1)] = "62300"  # the minute that ENDS at the deadline
    s.feed.closes[deadline] = "62310"  # the next minute's close is another trade: never this one (Codex)
    [closed] = s.desk.watch()
    assert (
        closed.id == held.id and closed.exit_reason == "Zeit" and closed.exit == Decimal("62300") * (1 - SLIP)
    )
    [row] = s.desk._db.query("SELECT closed_at FROM paper_trades WHERE id=?", (held.id,))
    assert from_wire(row["closed_at"]) == deadline
    assert [t.id for t in s.desk.open_trades()] == [own.id]


def test_the_time_stop_comes_from_trading_yaml_and_is_bounded(tmp_path: Path) -> None:
    assert load_trading_config(CONFIG / "trading.yaml").max_hold == timedelta(hours=8)
    text = (CONFIG / "trading.yaml").read_text("utf-8").replace("max_hold_hours: 8", "max_hold_hours: 100")
    (tmp_path / "trading.yaml").write_text(text, "utf-8")
    with pytest.raises(ValueError, match="max_hold_hours"):
        load_trading_config(tmp_path / "trading.yaml")
    (tmp_path / "trading.yaml").write_text(text.replace("max_hold_hours: 100", "max_hold_hours: 6"), "utf-8")
    with pytest.raises(ValueError, match="Vielfaches von 4"):
        load_trading_config(tmp_path / "trading.yaml")


def test_a_target_after_the_time_stop_never_counts(setup: Any) -> None:
    """Codex 22.11.: the watch comes late (18:05), the target was hit at 18:03 — after the 18:00 deadline the
    trade is closed for time, like in the backtest, never for the target."""
    s = setup
    t0 = s.clock.now
    s.feed.binance, s.feed.bybit = Decimal("61900"), Decimal("61905")
    held = s.desk.place_limit(
        LONG, Decimal("62000"), t0 + timedelta(hours=1), source="arena", hold=timedelta(hours=8)
    )
    s.feed.candles = [(t0 + timedelta(minutes=k), "62500", "61500") for k in range(8 * 60)]
    s.feed.candles += [(t0 + timedelta(hours=8, minutes=k), "64500", "62500") for k in range(6)]
    s.feed.closes = {t: "62500" for t, _, _ in s.feed.candles}  # inside every candle's range (37.08)
    s.clock.now = t0 + timedelta(hours=8, minutes=5)
    [closed] = s.desk.watch()
    assert closed.id == held.id and closed.exit_reason == "Zeit"


def test_noah_25_11_a_slow_exchange_never_makes_open_trades_unclear(setup: Any) -> None:
    """25.11. live: each Binance call took ~1 s, the second walk chased the clock 60 passes long (70 s) and
    then said "unclear" — the arena refused every new pick for an hour while one trade was open. The walk
    ends at the moment the look began."""
    s = setup
    trade = s.desk.open(LONG)
    t0 = s.clock.now.replace(second=0, microsecond=0)
    s.feed.seconds = [(t0 + timedelta(seconds=i), "62050", "61950") for i in range(60)]
    s.clock.now = t0 + timedelta(seconds=10)

    def slow() -> None:  # every candle request costs 1.5 s
        s.clock.now += timedelta(milliseconds=1500)

    s.feed.on_klines = slow
    with s.desk._lock:
        assert s.desk.reconcile_all() is True
    row = s.desk._db.query("SELECT checked_until FROM paper_trades WHERE id=?", (trade.id,))[0]
    assert from_wire(row["checked_until"]) == t0 + timedelta(seconds=10)


def test_codex_25_11_a_fill_during_the_look_is_never_cancelled_by_hand(setup: Any) -> None:
    """The look ends where it began: a minute that finished during it (here with the fill) is looked at
    once more before a waiting order is cancelled — never cancelled as if it had not filled."""
    s = setup
    t0 = s.clock.now
    waiting = s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    s.feed.candles = [(t0, "62300", "62100"), (t0 + timedelta(minutes=1), "62300", "62100")]
    s.clock.now = t0 + timedelta(minutes=2)

    def a_minute_finishes() -> None:
        s.feed.on_klines = None
        s.clock.now = t0 + timedelta(minutes=3, seconds=1)
        s.feed.candles.append((t0 + timedelta(minutes=2), "62100", "61990"))  # traded below: filled
        s.feed.seconds = [(t0 + timedelta(minutes=3), "62050", "62010")]

    s.feed.on_klines = a_minute_finishes
    closed = s.desk.close_now(waiting.id)
    assert closed.exit_reason == "von Hand" and closed.state == "closed" and closed.pnl is not None


def test_noah_25_11_a_limit_ending_inside_a_second_still_expires(setup: Any) -> None:
    """25.11. live: an occasion's limit lives 15 min from the look (17:34:29.690); the walk moves in whole
    seconds, stopped at :29.000 and the order waited forever. It ends with its last whole second."""
    s = setup
    t0 = s.clock.now
    ends = t0 + timedelta(minutes=1, seconds=29, milliseconds=690)
    s.desk.place_limit(LONG, Decimal("62000"), ends, source="arena:claude")
    s.feed.candles = [(t0, "62300", "62100")]
    s.feed.seconds = [(t0 + timedelta(minutes=1, seconds=i), "62300", "62100") for i in range(40)]
    s.clock.now = t0 + timedelta(minutes=1, seconds=35)
    assert s.desk.watch() == [] and s.desk.open_trades() == []
    [expired] = s.desk.recent()
    assert expired.state == "expired" and expired.exit_reason == "Limit nicht gefüllt"


def test_noah_25_11_a_dust_position_is_refused_not_booked(setup: Any) -> None:
    """25.11. live: a waiting BTC short held nearly all the cash and the arena's next picks were booked at
    0.00002 SOL / 0.00007 UNI (0.00 $ results). Less than a quarter of the normal size left → refused."""
    from ace_core.trading import risk_check

    s_config = setup.state["config"]
    order = Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000"))

    def check(free: str) -> tuple[list[str], Decimal, Decimal]:
        return risk_check(
            order, Decimal("62000"), config=s_config, equity=Decimal(10000), free_cash=Decimal(free),
            today_trades=0, today_pnl=Decimal(0), open_symbols=set(), last_loss_at=None,
            now=setup.clock.now, news_block=None,
        )  # fmt: skip

    full, size, _ = check("10000")
    assert full == [] and size > 0  # ~0.098 BTC = ~6,100 $ of cash at 1 % risk
    why, small, _ = check("2000")  # ~1/3 of it fits: still a real trade
    assert why == [] and size / 4 < small < size
    # around the line (~1,385 $ = a quarter of ~5,540 $): the unrounded share decides, as in the backtest
    assert any("Zu wenig" in w for w in check("1300")[0]) and check("1500")[0] == []
    # exactly a quarter is still allowed, a cent less is not — unrounded, as in the backtest (Codex r2)
    from ace_core.trading import _fees

    fee_in, _, fee_stop = _fees(s_config, False)
    stop_fill = Decimal(61000) * (1 - s_config.slippage_pct / 100)  # the stop fills slipped (37.06)
    per_unit = (Decimal(62000) - stop_fill) + fee_in * Decimal(62000) + fee_stop * stop_fill
    quarter = Decimal(10000) * s_config.risk_pct / 100 / per_unit * Decimal("0.25")
    line = quarter * Decimal(62000) * (1 + fee_in)
    assert check(str(line + Decimal("0.0001")))[0] == []  # Decimal division: a hair above the line
    assert any("Zu wenig" in w for w in check(str(line - Decimal("0.01")))[0])
    why, _, _ = check("1")  # a dust remainder
    assert any("Zu wenig freies Kapital" in w for w in why)


def test_noah_26_11_a_position_holds_at_most_30_percent_of_the_account(setup: Any) -> None:
    """Noah 26.11. („du hast die Entscheidung“): 1 % risk with a tight stop wanted ~61 % of the account in one
    trade; the real trading.yaml caps it at 30 % — the risk then is less than 1 %, never more."""
    from ace_core.trading import risk_check

    real = replace(load_trading_config(CONFIG / "trading.yaml"), paper_start=Decimal(10000))
    assert real.max_position_pct == Decimal(30)
    order = Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000"))

    def check(config: Any) -> tuple[list[str], Decimal, Decimal]:
        return risk_check(
            order, Decimal("62000"), config=config, equity=Decimal(10000), free_cash=Decimal(10000),
            today_trades=0, today_pnl=Decimal(0), open_symbols=set(), last_loss_at=None,
            now=setup.clock.now, news_block=None,
        )  # fmt: skip

    why, size, risk = check(real)
    assert why == [] and size * Decimal(62000) <= Decimal(3000) and size * Decimal(62000) > Decimal(2990)
    assert risk < Decimal(100)  # less than 1 % of 10,000 at risk — the cap only ever lowers the risk
    _, uncapped, full_risk = check(replace(real, max_position_pct=Decimal(100)))
    assert uncapped > size * Decimal("1.5") and Decimal(99) < full_risk <= Decimal(100)
    # a wide stop stays at 1 % risk: the cap does not bite
    wide = Order("ETH/USDT", "long", Decimal("55000"), Decimal("80000"))
    why, size, risk = risk_check(
        wide, Decimal("62000"), config=real, equity=Decimal(10000), free_cash=Decimal(10000),
        today_trades=0, today_pnl=Decimal(0), open_symbols=set(), last_loss_at=None,
        now=setup.clock.now, news_block=None,
    )  # fmt: skip
    assert why == [] and Decimal(99) < risk <= Decimal(100) and size * Decimal(62000) < Decimal(3000)


def test_arena_min_stop_distance_only_for_the_arena_desk(setup: Any) -> None:
    """21.12.: a stop under ``min_stop_pct`` is refused (long and short); 0 = off; the yaml carries 1.5."""
    from ace_core.trading import risk_check

    real = load_trading_config(CONFIG / "trading.yaml")
    assert real.arena is not None and real.arena.min_stop_pct == Decimal("1.5")
    assert real.min_stop_pct == 0  # only the arena desk's config copies it (assistant.arena_config)

    def check(side: str, stop: str, target: str, minimum: str) -> list[str]:
        return risk_check(
            Order("ETH/USDT", side, Decimal(stop), Decimal(target)), Decimal("1000"),
            config=replace(real, paper_start=Decimal(10000), min_stop_pct=Decimal(minimum)),
            equity=Decimal(10000), free_cash=Decimal(10000), today_trades=0, today_pnl=Decimal(0),
            open_symbols=set(), last_loss_at=None, now=setup.clock.now, news_block=None,
        )[0]  # fmt: skip

    assert any("Stop zu eng" in w for w in check("long", "990", "1030", "1.5"))  # 1.0 %
    assert any("Stop zu eng" in w for w in check("short", "1010", "970", "1.5"))
    assert not any("Stop zu eng" in w for w in check("long", "980", "1060", "1.5"))  # 2.0 %
    assert not any("Stop zu eng" in w for w in check("long", "990", "1030", "0"))  # off
    assert not any("Stop zu eng" in w for w in check("long", "985", "1050", "1.5"))  # exactly 1.5 % passes
    assert any("Stop zu eng" in w for w in check("long", "985.1", "1050", "1.5"))  # just under
    assert not any("Stop zu eng" in w for w in check("short", "1020", "950", "1.5"))


def test_codex_14_02_trades_copied_from_the_arena_never_count_for_live(setup: Any) -> None:
    """Decision 21.11.: the arena's model picks are paper only and never count for stage 3 — the copies Ace
    books in his own account when he follows the arena (``ace:arena``, 25.11.) neither."""
    with setup.desk._db.transaction() as conn:
        for i, (source, r) in enumerate([("ace:arena", "3")] * 150 + [("scanner", "2"), ("scanner", "-1")]):
            conn.execute(
                "INSERT INTO paper_trades (id, symbol, side, qty, entry, stop, risk, fee, opened_at,"
                " checked_until, state, source, quotes, pnl, result_r, closed_at) VALUES"
                " (?, 'ETH/USDT', 'long', '1', '1', '0.5', '1', '0', '2026-11-25T00:00:00Z', '', 'closed', ?,"
                " '[]', ?, ?, ?)",
                (f"x{i:04d}", source, r, r, f"2026-11-25T{i // 60:02d}:{i % 60:02d}:00Z"),
            )  # fmt: skip
    stats = setup.desk.journal_stats()
    assert stats["trades"] == 2 and stats["profit_factor"] == Decimal(2)  # 150 copied wins do not count
    progress = {label: ok for label, ok, _ in live_progress(stats)}
    assert not progress["≥ 100 Trades"]


def test_codex_14_05_the_gate_judges_a_waiting_order_over_its_whole_life(setup: Any) -> None:
    """A resting limit order fills later without a new check: the news rule gets its end, a market order
    (or a limit through the price) only the moment of now."""
    s = setup
    seen: list[tuple[datetime, datetime]] = []

    def news(now: datetime, until: datetime) -> str | None:
        seen.append((now, until))
        return "News-Regel: CPI um 14:30 Uhr" if until > now else None

    s.desk._news = news
    end = s.clock.now + timedelta(hours=4)
    with pytest.raises(TradingRefused, match="CPI"):
        s.desk.place_limit(LONG, Decimal("62000"), end, source="scanner")
    assert seen[-1] == (s.clock.now, end)
    assert s.desk.open_trades() == []
    # a limit through the live price takes liquidity now: only the moment of now (Codex r1)
    s.feed.binance, s.feed.bybit = Decimal("61900"), Decimal("61905")
    assert s.desk.place_limit(LONG, Decimal("62000"), end, source="scanner").state == "open"
    assert seen[-1] == (s.clock.now, s.clock.now)
    s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))  # a market order: now too
    assert seen[-1] == (s.clock.now, s.clock.now)


def test_codex_14r2_02_a_release_added_after_placing_cancels_the_waiting_order(setup: Any) -> None:
    """The rule was judged at placement; a release that appears in the calendar later would still be filled
    into. Every look asks again — the rule says no → the order is cancelled, never filled."""
    s = setup
    t0 = s.clock.now
    calls: list[tuple[datetime, datetime]] = []

    def news(now: datetime, until: datetime) -> str | None:
        calls.append((now, until))
        return s.state["news"]

    s.desk._news = news
    waiting = s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=4), source="scanner")
    assert waiting.state == "pending"
    s.feed.candles = [(t0, "62100", "62050")]  # not filled
    s.clock.now = t0 + timedelta(minutes=1)
    assert s.desk.watch() == [] and s.desk.open_trades()[0].state == "pending"  # quiet: it keeps waiting
    assert calls[-1] == (s.clock.now, t0 + timedelta(hours=4))  # what is left of its life
    s.state["news"] = "News-Regel: CPI m/m um 14:30 Uhr"  # the calendar learned a release
    s.feed.candles += [(t0 + timedelta(minutes=1), "62100", "62050")]
    s.clock.now = t0 + timedelta(minutes=2)
    assert s.desk.watch() == []  # a cancelled order is no closed trade (no notice)
    assert s.desk.open_trades() == []
    (row,) = s.desk._db.query("SELECT state, exit_reason FROM paper_trades")
    assert row["state"] == "expired" and "CPI" in row["exit_reason"]


def test_codex_14r2_02_a_fill_before_the_recheck_stands(setup: Any) -> None:
    s = setup
    t0 = s.clock.now
    s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=4), source="scanner")
    s.state["news"] = "News-Regel: CPI"
    s.feed.candles = [(t0, "62100", "61990")]  # filled in the first minute — known before the release
    s.clock.now = t0 + timedelta(minutes=1)
    s.desk.watch()
    (trade,) = s.desk.open_trades()
    assert trade.state == "open"  # an open position is never touched by the news rule


def test_codex_14r2_02_r2_a_trade_closed_while_the_rule_is_asked_is_still_told(setup: Any) -> None:
    """Codex r2: the calendar is asked outside the lock — meanwhile the order may fill AND close; that close
    must still reach the notices, and a broken check never stops the watch."""
    s = setup
    t0 = s.clock.now
    s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=4), source="scanner")
    s.feed.candles = [(t0, "62100", "62050")]
    s.clock.now = t0 + timedelta(minutes=1)

    def news(now: datetime, until: datetime) -> str | None:  # while asked: filled, then the stop
        s.feed.candles += [
            (t0 + timedelta(minutes=1), "62100", "61990"),
            (t0 + timedelta(minutes=2), "62000", "60900"),
        ]
        s.clock.now = t0 + timedelta(minutes=3)
        return "News-Regel: CPI"

    s.desk._news = news
    assert [t.exit_reason for t in s.desk.watch()] == ["Stop"]


def test_codex_14r2_02_r3_a_broken_calendar_cancels_and_never_stops_the_watch(setup: Any) -> None:
    s = setup
    t0 = s.clock.now
    s.desk.place_limit(LONG, Decimal("62000"), t0 + timedelta(hours=1), source="scanner")
    s.feed.candles = [(t0, "62100", "62050")]
    s.clock.now = t0 + timedelta(minutes=1)

    def broken(now: datetime, until: datetime) -> str | None:
        raise RuntimeError("calendar")

    s.desk._news = broken
    assert s.desk.watch() == []  # no crash, no notice …
    assert s.desk.open_trades() == []  # … and fail-closed: a rule that cannot be checked cancels (Codex r3)
    (row,) = s.desk._db.query("SELECT state, exit_reason FROM paper_trades")
    assert row["state"] == "expired" and "nicht prüfbar" in row["exit_reason"]


def test_a_slow_history_walk_gets_a_fresh_quote_instead_of_a_refusal(setup: Any) -> None:
    """20.12.: ~30 open arena trades made the walk outlast the 20 s quote age — most picks were refused."""
    s = setup
    s.desk.open(LONG)  # one open trade: its history gets walked at the next booking
    t0 = s.clock.now
    s.feed.candles = [(t0 + timedelta(minutes=i), "62050", "61950") for i in range(7)]
    s.feed.seconds = [
        (t0 + timedelta(minutes=m, seconds=i), "62050", "61950") for m in (3, 4, 5) for i in range(60)
    ]
    s.clock.now = t0 + timedelta(minutes=3, seconds=5)
    state = {"quotes": 0, "slow": 1}

    def a_minute_passes() -> None:
        state["quotes"] += 1
        if state["quotes"] == 1:  # a minute finishes while the quote is fetched
            s.clock.now += timedelta(seconds=60)

    def slow_walk() -> None:
        if state["quotes"] >= 1 and state["slow"]:  # the candle fetch right after that quote takes 30 s
            state["slow"] = 0
            s.clock.now += timedelta(seconds=30)

    s.feed.on_quote = a_minute_passes
    s.feed.on_klines = slow_walk
    second = s.desk.open(Order("ETH/USDT", "long", Decimal("61000"), Decimal("64000")))
    assert second.state == "open" and state["slow"] == 0


def _walks_during(s: Any, ttl: timedelta | None) -> int:
    """Book two orders 15 s apart on an account with one open trade; candle fetches of the second booking."""
    s.desk._walk_ttl = ttl
    small = lambda symbol: Order(symbol, "long", Decimal("59000"), Decimal("70000"))  # noqa: E731 — ~20 % each
    s.desk.open(small("BTC/USDT"))
    t0 = s.clock.now
    s.feed.seconds = [(t0 + timedelta(seconds=i), "62050", "61950") for i in range(240)]
    s.feed.candles = [(t0 + timedelta(minutes=i), "62050", "61950") for i in range(4)]
    calls = {"n": 0}
    s.feed.on_klines = lambda: calls.update(n=calls["n"] + 1)
    s.clock.now = t0 + timedelta(seconds=100)  # older than any ttl: a real walk
    s.desk.open(small("ETH/USDT"))
    after_first = calls["n"]
    s.clock.now = t0 + timedelta(seconds=115)
    s.desk.open(small("SOL/USDT"))
    assert after_first > 0
    return calls["n"] - after_first


def test_a_desk_with_a_walk_ttl_reuses_a_walk_of_the_last_minute(setup: Any) -> None:
    """20.12.: ~30 open trades x 2 walks per pick made an arena look last minutes (picks refused)."""
    assert _walks_during(setup, ARENA_WALK_TTL) == 0


def test_every_other_desk_walks_before_every_booking(setup: Any) -> None:
    assert _walks_during(setup, None) > 0


def test_a_walk_older_than_the_ttl_is_walked_again(setup: Any) -> None:
    assert _walks_during(setup, timedelta(seconds=5)) > 0
