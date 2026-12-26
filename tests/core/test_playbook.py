"""Ace's playbook: mechanical setups, honest backtest, fail-closed activation."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from ace_core import playbook as pb
from ace_core.official import SourceError
from ace_core.trading import TradingConfig, TradingError
from ace_kernel.clock import to_wire
from ace_kernel.db import Database

T0 = datetime(2026, 3, 2, 0, 0, tzinfo=UTC)
TRADING = TradingConfig(session=None)


def rising(
    n: int, start: datetime = T0, step: timedelta = timedelta(hours=1), slope: float = 0.1
) -> list[pb.Bar]:
    out = []
    for i in range(n):
        c = 100 + slope * i
        out.append(pb.Bar(start + step * i, c - 0.05, c + 0.3, c - 0.3, c, 10.0))
    return out


def daily_up(n: int = 260, end: datetime = T0) -> list[pb.Bar]:
    return rising(n, end - timedelta(days=n), timedelta(days=1), slope=1.0)


def pullback_history() -> list[pb.Bar]:
    bars = rising(pb.WARMUP + 60)
    prep = pb.prepare(bars, daily_up())
    e20 = prep.ema20[-1]
    assert e20 is not None
    t = bars[-1].t + timedelta(hours=1)
    bars.append(pb.Bar(t, e20 + 0.05, e20 + 0.5, e20 - 0.1, e20 + 0.35, 12.0))
    return bars


# --- indicators -----------------------------------------------------------------------------------------
def test_indicators() -> None:
    assert pb.sma([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]
    e = pb.ema([1.0] * 5 + [2.0], 3)
    assert e[:2] == [None, None] and e[2] == 1.0 and e[5] == pytest.approx(1.5)
    a = pb.atr(rising(30), 14)
    assert a[12] is None and a[13] is not None and a[-1] == pytest.approx(0.6, abs=0.05)


# --- setups ---------------------------------------------------------------------------------------------
def test_trend_pullback_fires_with_stop_and_2r_target() -> None:
    bars = pullback_history()
    signals = pb.detect(pb.prepare(bars, daily_up()), len(bars) - 1, "BTC/USDT", 2.0)
    pull = [s for s in signals if s.setup == "trend_pullback"]
    assert len(pull) == 1
    s = pull[0]
    assert s.stop < s.entry_ref < s.target
    assert s.target - s.entry_ref == pytest.approx(2 * (s.entry_ref - s.stop))


def test_no_long_under_the_200_day_average() -> None:
    bars = pullback_history()
    falling = list(reversed([replace(b, t=b.t) for b in daily_up()]))
    falling = [replace(b, t=daily_up()[k].t) for k, b in enumerate(falling)]
    assert pb.detect(pb.prepare(bars, falling), len(bars) - 1, "BTC/USDT", 2.0) == []


def test_a_signal_never_uses_the_future() -> None:
    bars = pullback_history()
    i = len(bars) - 1
    future = bars + [pb.Bar(bars[-1].t + timedelta(hours=k), 50, 51, 1, 2, 999) for k in range(1, 30)]
    a = pb.detect(pb.prepare(bars, daily_up()), i, "BTC/USDT", 2.0)
    b = pb.detect(pb.prepare(future, daily_up()), i, "BTC/USDT", 2.0)
    assert a == b


def test_the_daily_regime_only_counts_finished_days() -> None:
    hourly = rising(10)
    daily = [pb.Bar(T0 - timedelta(days=1), 1, 1, 1, 1, 1), pb.Bar(T0, 1, 1, 1, 1, 1)]  # today still running
    prep = pb.prepare(hourly, daily, regime_days=1)
    assert prep.regime[0] is False  # yesterday (1 > 1 is False), never today's unfinished candle


C = pb.Costs(maker=0.0008, taker=0.001, slip=0.0)


# --- simulation -----------------------------------------------------------------------------------------
def test_r_matches_the_paper_gate_formula() -> None:
    c = pb.Costs(maker=0.0008, taker=0.001, slip=0.0)
    # risk = 100-90 + 0.0008*100 + 0.001*90 = 10.17 ; reward at 120 = 20 - 0.08 - 0.0008*120 = 19.824
    assert pb.r_multiple(100, 90, 120, c.maker, c.maker, c) == pytest.approx(19.824 / 10.17)
    assert pb.r_multiple(100, 90, 90, c.maker, c.taker, c) == pytest.approx(-1.0)


def test_limit_orders_fill_only_when_the_price_trades_through() -> None:
    """Noah 22.11. „Ja, Limit-Orders“: a touch fills nothing; a candle opening under the limit fills as
    taker."""
    c = pb.Costs(maker=0.0008, taker=0.001, slip=0.0002)
    t = datetime(2026, 11, 22, 10, tzinfo=UTC)
    assert pb.fill_entry(pb.Bar(t, 100, 101, 100, 100.5, 1), 100, c) is None  # low == limit: no fill
    assert pb.fill_entry(pb.Bar(t, 100, 101, 99.9, 100.5, 1), 100, c) == (100, c.maker, True)
    entry, fee, resting = pb.fill_entry(pb.Bar(t, 99, 101, 98, 100, 1), 100, c)  # type: ignore[misc]
    assert (fee, resting) == (c.taker, False) and entry == pytest.approx(99 * 1.0002)
    touch = pb.Bar(t, 105, 110, 104, 109, 1)
    assert pb.fill_exit(touch, 95, 110, c) is None  # the target was only touched
    assert pb.fill_exit(pb.Bar(t, 105, 110.1, 104, 109, 1), 95, 110, c) == (110, c.maker, "Ziel")
    assert pb.fill_exit(pb.Bar(t, 105, 110.1, 94, 109, 1), 95, 110, c)[2] == "Stop"  # type: ignore[index]
    assert pb.fill_exit(pb.Bar(t, 105, 110.1, 104, 109, 1), 95, 110, c, target_ok=False) is None


def test_stop_and_target_in_one_candle_is_the_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    bars = rising(pb.WARMUP + 5)
    signal = pb.Signal("trend_pullback", "BTC/USDT", bars[pb.WARMUP].t, 120.0, 119.0, 123.0, "x")
    calls = {"n": 0}

    def fake_detect(prep: Any, i: int, symbol: str, rr: float, setups: Any = pb.SETUPS) -> list[pb.Signal]:
        calls["n"] += 1
        return [signal] if i == pb.WARMUP else []

    monkeypatch.setattr(pb, "detect", fake_detect)
    nxt = bars[pb.WARMUP + 1]
    bars[pb.WARMUP + 1] = pb.Bar(nxt.t, 120.0, 125.0, 118.0, 121.0, 1.0)  # both touched
    trades = pb.simulate(
        {"BTC/USDT": pb.prepare(bars, daily_up())}, "trend_pullback", pb.PlaybookConfig(), TRADING
    )
    # the slipped stop is part of the risk unit (Codex 37.06): the stop costs exactly 1 R, never more
    assert len(trades) == 1 and trades[0].reason == "Stop" and abs(trades[0].r + 1) < 1e-9


def test_the_backtest_fills_like_a_resting_limit_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Noah 22.11.: the limit (signal close 120) must be traded through in the NEXT candle, else no trade; the
    target never counts in the candle the entry filled in (which came first inside it is unknown)."""
    bars = rising(pb.WARMUP + 5)
    signal = pb.Signal("trend_pullback", "BTC/USDT", bars[pb.WARMUP].t, 120.0, 119.0, 123.0, "x")
    monkeypatch.setattr(pb, "detect", lambda prep, i, *a, **k: [signal] if i == pb.WARMUP else [])
    nxt = bars[pb.WARMUP + 1]

    def run() -> list[pb.SimTrade]:
        prep = pb.prepare(bars, daily_up())
        return pb.simulate({"BTC/USDT": prep}, "trend_pullback", pb.PlaybookConfig(), TRADING)

    bars[pb.WARMUP + 1] = pb.Bar(nxt.t, 120.0, 125.0, 120.0, 124.0, 1.0)  # the limit only touched
    assert run() == []
    bars[pb.WARMUP + 1] = pb.Bar(nxt.t, 120.5, 125.0, 119.5, 124.0, 1.0)  # filled, target above in it too
    [trade] = run()
    assert trade.reason == "Ziel" and trade.exit_at == bars[pb.WARMUP + 2].t + timedelta(hours=1)


def test_the_time_stop_closes_at_market_when_the_hours_are_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """Noah 22.11.: an automatic trade closes after 8 h at the close of the candle the time ends in (taker +
    slippage) — neither stop nor target were reached."""
    bars = rising(pb.WARMUP + 20, slope=0.0)  # flat: 99.7 … 100.3, never 95 nor 110
    signal = pb.Signal("trend_pullback", "BTC/USDT", bars[pb.WARMUP].t, 100.1, 95.0, 110.0, "x")
    monkeypatch.setattr(pb, "detect", lambda prep, i, *a, **k: [signal] if i == pb.WARMUP else [])
    prep = pb.prepare(bars, daily_up())
    held = replace(TRADING, max_hold=timedelta(hours=8))
    [trade] = pb.simulate({"BTC/USDT": prep}, "trend_pullback", pb.PlaybookConfig(), held)
    assert trade.reason == "Zeit" and trade.exit_at - trade.entry_at == timedelta(hours=8)
    [never] = pb.simulate({"BTC/USDT": prep}, "trend_pullback", pb.PlaybookConfig(), TRADING)
    assert never.reason == "Ende"  # without a time stop it stays open to the end
    assert pb.fingerprint(pb.PlaybookConfig(), held) != pb.fingerprint(pb.PlaybookConfig(), TRADING)


def test_stats_and_judge() -> None:
    t = [
        pb.SimTrade("a", "BTC/USDT", T0, T0 + timedelta(hours=k), r, "") for k, r in enumerate([2, -1, -1, 2])
    ]
    s = pb.stats(t)
    assert s["trades"] == 4 and s["profit_factor"] == 2.0 and s["expectancy_r"] == 0.5
    assert pb.stats([])["profit_factor"] is None and pb.stats([])["expectancy_r"] is None
    only_wins = pb.stats(t[:1])
    assert only_wins["profit_factor"] is None and only_wins["no_losses"] is True
    assert pb.pf_text(only_wins) == "∞ (kein Verlust)" and pb.pf_text(pb.stats([])) == "unklar"
    assert s["max_drawdown_pct"] == pytest.approx(2.0, abs=0.1)
    cfg = pb.PlaybookConfig(min_trades_oos=4)
    assert pb.judge(s, s, cfg) == []
    assert pb.judge(s, pb.stats(t[:1]), cfg)  # too few trades in the test part


# --- activation is fail-closed --------------------------------------------------------------------------
def report(active: bool, at: datetime, cfg: pb.PlaybookConfig | None = None) -> dict[str, Any]:
    print_ = pb.fingerprint(cfg or pb.PlaybookConfig(), TRADING)
    return {"schema": 1, "generated_at": to_wire(at), "fingerprint": print_,
            "setups": {"trend_pullback": {"active": active}}}  # fmt: skip


def test_only_passed_enabled_fresh_setups_trade() -> None:
    cfg = pb.PlaybookConfig()
    assert pb.active_setups(report(True, T0), cfg, TRADING, T0 + timedelta(days=1)) == {"trend_pullback"}
    assert pb.active_setups(report(False, T0), cfg, TRADING, T0) == set()
    assert pb.active_setups(report(True, T0), cfg, TRADING, T0 + timedelta(days=9)) == set()  # stale
    assert pb.active_setups(report(True, T0 + timedelta(days=1)), cfg, TRADING, T0) == set()  # future
    assert pb.active_setups(None, cfg, TRADING, T0) == set()
    assert pb.active_setups(report(True, T0), replace(cfg, enabled=()), TRADING, T0) == set()


def test_a_rule_change_voids_the_old_pass() -> None:
    cfg = pb.PlaybookConfig()
    passed = report(True, T0)
    assert pb.active_setups(passed, replace(cfg, rr=3.0), TRADING, T0) == set()
    assert pb.active_setups(passed, cfg, replace(TRADING, fee_pct=TRADING.fee_pct * 2), T0) == set()
    assert pb.active_setups(passed, replace(cfg, report_max_age_days=5), TRADING, T0) == {"trend_pullback"}


def test_judge_uses_full_precision() -> None:
    cfg = pb.PlaybookConfig(min_trades_oos=1)
    almost = {"trades": 30, "profit_factor": 1.196, "no_losses": False, "expectancy_r": 0.0496}
    why = pb.judge({"profit_factor": 1.5, "no_losses": False}, almost, cfg)
    assert any("Profit-Faktor" in w for w in why) and any("Erwartung" in w for w in why)


def test_playbook_config_is_validated(tmp_path: Path) -> None:
    path = tmp_path / "trading.yaml"
    path.write_text("version: 1\n", "utf-8")
    assert pb.load_playbook_config(path) is None
    path.write_text("version: 1\nplaybook:\n  enabled: [trend_pullback]\n  rr: 1\n", "utf-8")
    with pytest.raises(ValueError, match="rr"):
        pb.load_playbook_config(path)
    path.write_text("version: 1\nplaybook:\n  enabled: [moon]\n", "utf-8")
    with pytest.raises(ValueError, match="enabled"):
        pb.load_playbook_config(path)
    real = pb.load_playbook_config(Path(__file__).resolve().parents[2] / "config" / "trading.yaml")
    assert real is not None and real.rr >= 2 and real.min_pf_oos > 1


# --- candles --------------------------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    pauses: list[float] = []
    monkeypatch.setattr(pb, "_sleep", pauses.append)
    return pauses


def kline(t: datetime, o: float = 1, h: float = 2, low: float = 0.5, c: float = 1.5) -> list[Any]:
    return [int(t.timestamp() * 1000), str(o), str(h), str(low), str(c), "10"]


def test_finished_candles_are_kept_and_only_newer_ones_fetched(tmp_path: Path) -> None:
    """22.11.: two years of 15-min candles took ~146 s per market — a finished candle never changes."""
    import re

    rows = [kline(T0 + timedelta(hours=k)) for k in range(48)]
    calls: list[str] = []

    def binance(url: str, **kw: Any) -> bytes:
        calls.append(url)
        start = int(re.search(r"startTime=(\d+)", url).group(1))  # type: ignore[union-attr]
        return json.dumps([r for r in rows if r[0] >= start][:1000]).encode()

    def ms(t: datetime) -> str:
        return f"startTime={int(t.timestamp() * 1000)}"

    first = pb.cached_bars("BTC/USDT", "1h", T0, T0 + timedelta(hours=24), tmp_path, fetch=binance)
    assert len(first) == 24 and len(calls) == 1
    calls.clear()
    later = pb.cached_bars(
        "BTC/USDT", "1h", T0 + timedelta(hours=2), T0 + timedelta(hours=30), tmp_path, fetch=binance
    )
    assert len(calls) == 1 and ms(T0 + timedelta(hours=24)) in calls[0]  # only the six new hours
    direct = pb.fetch_bars("BTC/USDT", "1h", T0 + timedelta(hours=2), T0 + timedelta(hours=30), fetch=binance)
    assert later == direct  # exactly what Binance itself gives
    # a broken file is never trusted half, a file that starts too late never covers the window
    path = tmp_path / "klines-BTCUSDT-1h.json"
    path.write_text("[[1, 2", "utf-8")
    calls.clear()
    assert len(pb.cached_bars("BTC/USDT", "1h", T0, T0 + timedelta(hours=30), tmp_path, fetch=binance)) == 30
    assert ms(T0) in calls[0]
    calls.clear()
    earlier = json.dumps([kline(T0 - timedelta(hours=1)), *rows]).encode()
    wider = pb.cached_bars(
        "BTC/USDT", "1h", T0 - timedelta(hours=1), T0 + timedelta(hours=30), tmp_path,
        fetch=lambda url, **kw: earlier,
    )  # fmt: skip
    assert wider[0].t == T0 - timedelta(hours=1)  # the file started too late: fetched whole again
    # an implausible kept candle (low above high) throws the whole file away
    bad = json.loads(path.read_text("utf-8"))
    bad[3][3] = 99.0
    path.write_text(json.dumps(bad), "utf-8")
    calls.clear()
    pb.cached_bars("BTC/USDT", "1h", T0, T0 + timedelta(hours=30), tmp_path, fetch=binance)
    assert ms(T0) in calls[0]
    # Codex: a cache newer than the window (end not on a full hour) gives exactly the window, without a call
    calls.clear()
    window = pb.cached_bars(
        "BTC/USDT", "1h", T0, T0 + timedelta(hours=10, minutes=7), tmp_path, fetch=binance
    )
    assert [x.t for x in window][-1] == T0 + timedelta(hours=9) and len(window) == 10 and calls == []
    path.write_text("[{}]", "utf-8")  # valid JSON, wrong shape: fetched again, never an error
    calls.clear()
    assert len(pb.cached_bars("BTC/USDT", "1h", T0, T0 + timedelta(hours=30), tmp_path, fetch=binance)) == 30
    assert ms(T0) in calls[0]


def test_a_flaky_page_is_asked_again_never_skipped(_no_waiting: list[float]) -> None:
    """2026-10-12: ~190 pages for 10 markets — one hiccup used to throw the whole backtest away."""
    rows = [kline(T0), kline(T0 + timedelta(hours=1))]
    answers: list[Any] = [SourceError("reset"), SourceError("timeout"), json.dumps(rows).encode()]

    def flaky(url: str, **kw: Any) -> bytes:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    bars = pb.fetch_bars("BTC/USDT", "1h", T0, T0 + timedelta(hours=2), fetch=flaky)
    assert [b.t for b in bars] == [T0, T0 + timedelta(hours=1)]
    assert _no_waiting == list(pb.PAGE_RETRIES)


def test_fetch_bars_refuses_gaps_and_nonsense() -> None:
    rows = [kline(T0), kline(T0 + timedelta(hours=2))]
    with pytest.raises(TradingError, match="Lücken"):
        pb.fetch_bars(
            "BTC/USDT", "1h", T0, T0 + timedelta(hours=3), fetch=lambda u, **k: json.dumps(rows).encode()
        )
    bad = [kline(T0, h=0.1)]
    with pytest.raises(TradingError, match="unplausibel"):
        pb.fetch_bars(
            "BTC/USDT", "1h", T0, T0 + timedelta(hours=3), fetch=lambda u, **k: json.dumps(bad).encode()
        )

    def down(url: str, **kw: Any) -> bytes:
        raise SourceError("x")

    with pytest.raises(TradingError):
        pb.fetch_bars("BTC/USDT", "1h", T0, T0 + timedelta(hours=3), fetch=down)
    with pytest.raises(TradingError):
        pb.fetch_bars("PEPE/USDT", "1h", T0, T0, fetch=down)


def test_fetch_bars_refuses_a_missing_newest_candle() -> None:
    rows = [kline(T0), kline(T0 + timedelta(hours=1))]  # the candle of 02:00 is missing
    with pytest.raises(TradingError, match="unvollständig"):
        pb.fetch_bars(
            "BTC/USDT", "1h", T0, T0 + timedelta(hours=3), fetch=lambda u, **k: json.dumps(rows).encode()
        )


def test_a_too_young_market_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """25.11.: ZRO (listed 06/2024) stopped the 45-market backtest with no name — the error names it now."""
    monkeypatch.setattr(pb, "_sleep", lambda s: None)
    now = T0 + timedelta(days=1000)
    young = json.dumps([kline(now - timedelta(days=10))]).encode()  # history starts long after the window
    trading = replace(TRADING, allowlist=("ZRO/USDT",))
    with pytest.raises(TradingError, match=r"^ZRO/USDT: Kerzen-Historie unvollständig"):
        pb.load_history(pb.PlaybookConfig(), trading, fetch=lambda u, **k: young, clock=lambda: now)


def test_fetch_bars_drops_the_running_candle() -> None:
    rows = [kline(T0), kline(T0 + timedelta(hours=1))]
    bars = pb.fetch_bars("BTC/USDT", "1h", T0, T0 + timedelta(hours=1, minutes=30),
                         fetch=lambda u, **k: json.dumps(rows).encode())  # fmt: skip
    assert [b.t for b in bars] == [T0]


# --- the signal journal ---------------------------------------------------------------------------------
def test_a_signal_is_claimed_once(tmp_path: Path) -> None:
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: T0)
    s = pb.Signal("trend_pullback", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x")
    assert book.claim(s, "paper") is True
    assert book.claim(s, "paper") is False
    book.settle(s, "paper", trade_id="t1")
    assert book.recent()[0]["trade_id"] == "t1"


def test_observations_resolve_on_later_candles(tmp_path: Path) -> None:
    now = T0 + timedelta(hours=5)
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: now)
    win = pb.Signal("trend_pullback", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x")
    lose = pb.Signal("sweep_reclaim", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x")
    book.claim(win, "beobachtung")
    rows = {
        "trend": [
            kline(T0 + timedelta(hours=1), 100, 101, 99, 100.5),
            kline(T0 + timedelta(hours=2), 100, 105, 99.5, 104),
        ],
    }
    fetch = lambda url, **k: json.dumps(rows["trend"]).encode()  # noqa: E731
    rows["trend"] += [kline(T0 + timedelta(hours=k), 104, 104.5, 103.5, 104) for k in (3, 4)]
    assert book.resolve(C, 1.5, fetch=fetch) == 1
    row = book.recent()[0]
    assert row["outcome"] == "Ziel" and row["r"] == pytest.approx(
        pb.r_multiple(100, 98, 104, C.maker, C.maker, C)
    )
    book.claim(lose, "beobachtung")
    rows["trend"] = [kline(T0 + timedelta(hours=k), 100, 101, 97, 99) for k in range(1, 5)]
    book.resolve(C, 1.5, fetch=fetch)
    assert book.forward()["sweep_reclaim"]["n"] == 1 and book.forward()["sweep_reclaim"]["total_r"] < 0
    assert book.forward()["trend_pullback"]["no_losses"] is True


def test_an_observation_the_gate_would_refuse_is_not_counted(tmp_path: Path) -> None:
    now = T0 + timedelta(hours=3)
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: now)
    book.claim(pb.Signal("trend_pullback", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x"), "beobachtung")
    # the price ran away above the limit (100): the limit buy never filled — no trade, nothing counted
    rows = [kline(T0 + timedelta(hours=k), 103, 104.5, 102.5, 103) for k in (1, 2)]
    assert book.resolve(C, 1.5, fetch=lambda u, **k: json.dumps(rows).encode()) == 1
    assert book.recent()[0]["outcome"] == "nicht gefüllt" and book.forward()["trend_pullback"]["n"] == 0
    # a candle opening under the stop: a taker fill there would be under the stop — the gate refuses it
    book.claim(pb.Signal("sweep_reclaim", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x"), "beobachtung")
    rows[:] = [kline(T0 + timedelta(hours=k), 97, 98, 96, 97) for k in (1, 2)]
    assert book.resolve(C, 1.5, fetch=lambda u, **k: json.dumps(rows).encode()) == 1
    assert next(r for r in book.recent() if r["setup"] == "sweep_reclaim")["outcome"] == "verworfen"


def test_a_four_hour_observation_waits_four_hours_for_its_limit(tmp_path: Path) -> None:
    """Codex r1: a 4h lab signal's limit lives the whole next 4h candle; the target counts after it only."""
    now = T0 + timedelta(hours=7)
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: now)
    book.claim(pb.Signal("lab_x", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x"), "beobachtung")
    rows = [
        kline(T0 + timedelta(hours=1), 100.5, 101, 100.2, 100.8),
        kline(T0 + timedelta(hours=2), 100.8, 101, 100.3, 100.9),
        kline(T0 + timedelta(hours=3), 100.9, 105, 99.5, 104.5),  # filled in hour 3, the target too high
        kline(T0 + timedelta(hours=4), 104, 104.5, 103, 104),  # still the 4h candle of the fill
        kline(T0 + timedelta(hours=5), 104, 104.6, 103.5, 104),  # the next one: the target fills
        kline(T0 + timedelta(hours=6), 104, 104.5, 103.5, 104),
    ]
    fetch = lambda url, **k: json.dumps(rows).encode()  # noqa: E731
    assert book.resolve(C, 1.5, fetch=fetch, steps={"lab_x": timedelta(hours=4)}) == 1
    row = book.recent()[0]
    assert row["outcome"] == "Ziel" and row["r"] == pytest.approx(
        pb.r_multiple(100, 98, 104, C.maker, C.maker, C)
    )
    # as a 1h signal the same candles never filled in their first hour
    book.claim(pb.Signal("trend_pullback", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x"), "beobachtung")
    book.resolve(C, 1.5, fetch=fetch)
    assert next(r for r in book.recent() if r["setup"] == "trend_pullback")["outcome"] == "nicht gefüllt"


def test_a_fifteen_minute_observation_resolves_on_fifteen_minute_candles(tmp_path: Path) -> None:
    """Codex 22.11.: a short rule's limit lives one 15-min candle and its exits are read in 15-min steps."""
    q = timedelta(minutes=15)
    now = T0 + timedelta(hours=2)
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: now)
    book.claim(pb.Signal("lab_q", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x"), "beobachtung")  # closes 00:15
    asked: list[str] = []
    rows = [
        kline(T0 + q, 100.5, 101, 99.5, 100.8),  # 00:15: filled
        kline(T0 + 2 * q, 100.8, 104.5, 100.5, 104),  # 00:30: the target
        kline(T0 + 3 * q, 104, 104.5, 97, 98),  # 00:45: the stop — later, never first
    ] + [kline(T0 + k * q, 98, 99, 97.5, 98) for k in range(4, 8)]

    def fetch(url: str, **k: Any) -> bytes:
        asked.append(url)
        return json.dumps(rows).encode()

    assert book.resolve(C, 1.5, fetch=fetch, steps={"lab_q": q}) == 1
    assert "interval=15m" in asked[0] and book.recent()[0]["outcome"] == "Ziel"


def test_resolving_stops_with_the_kill_switch(tmp_path: Path) -> None:
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: T0 + timedelta(days=40))
    book.claim(pb.Signal("trend_pullback", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x"), "beobachtung")
    assert book.resolve(C, 1.5, fetch=lambda u, **k: b"[]", allowed=lambda: False) == 0
    assert book.recent()[0]["outcome"] == "offen"


def test_old_unresolved_observations_expire(tmp_path: Path) -> None:
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: T0 + timedelta(days=40))
    book.claim(pb.Signal("trend_pullback", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x"), "beobachtung")
    assert book.resolve(C, 1.5, fetch=lambda u, **k: b"[]") == 1
    assert book.recent()[0]["outcome"] == "abgelaufen"


def test_price_rounds_to_the_safe_side() -> None:
    assert str(pb.price(61234.567, "BTC/USDT")) == "61234.56"
    assert str(pb.price(0.087139, "DOGE/USDT")) == "0.08713"
    assert str(pb.price(0.087139999, "DOGE/USDT")) == "0.08713"  # never rounded UP first (Codex)
    assert str(pb.price(0.08714, "DOGE/USDT")) == "0.08714"
    assert str(pb.price(1.40179, "XRP/USDT")) == "1.4017"
    assert str(pb.price(13.3679, "LINK/USDT")) == "13.367"
    with pytest.raises(TradingError):
        pb.price(1.0, "PEPE/USDT")


def _always(signal_at: dict[int, float]) -> Any:
    """A detect() stand-in: a tight stop (hit by the next candle) and a far target on the given candles."""

    def fake(prep: Any, i: int, symbol: str, rr: float, setups: Any = pb.SETUPS) -> list[pb.Signal]:
        if i not in signal_at:
            return []
        c = prep.bars[i].c
        return [pb.Signal("trend_pullback", symbol, prep.bars[i].t, c, c * 0.997, c * 1.02, "x")]

    return fake


def test_daily_limits_are_shared_by_all_markets(monkeypatch: pytest.MonkeyPatch) -> None:
    bars = rising(pb.WARMUP + 40, slope=0.0)
    signals = {pb.WARMUP + k: 1.0 for k in range(0, 30)}
    monkeypatch.setattr(pb, "detect", _always(signals))
    prep = pb.prepare(bars, daily_up())
    limited = replace(TRADING, max_trades_per_day=2)
    trades = pb.simulate({"BTC/USDT": prep, "ETH/USDT": prep}, "trend_pullback", pb.PlaybookConfig(), limited)
    per_day: dict[Any, int] = {}
    for t in trades:
        day = t.entry_at.astimezone(pb.BERLIN).date()
        per_day[day] = per_day.get(day, 0) + 1
    assert per_day and max(per_day.values()) <= 2  # one account: never 2 BTC + 2 ETH


def test_in_sample_never_earns_in_the_test_period(monkeypatch: pytest.MonkeyPatch) -> None:
    trades = [pb.SimTrade("trend_pullback", "BTC/USDT", T0, T0 + timedelta(days=3), 3.0, "Ziel")]
    cut = T0 + timedelta(days=1)
    is_part = [t for t in trades if t.entry_at < cut and t.exit_at <= cut]
    assert is_part == []  # documents the rule used in backtest()
    src = Path(pb.__file__).read_text("utf-8")
    assert "t.entry_at < cut and t.exit_at <= cut" in src


def test_scanner_and_backtest_compute_the_same_indicators() -> None:
    long = rising(5000, slope=0.37)
    long = [replace(b, c=b.c + (7 if k % 13 == 0 else 0)) for k, b in enumerate(long)]  # some noise
    tail = long[-(pb.WARMUP + 50) :]  # what the scanner fetches
    full, short = pb.prepare(long, daily_up()), pb.prepare(tail, daily_up())
    for name in ("ema20", "ema50", "ema200", "atr14"):
        a, b = getattr(full, name)[-1], getattr(short, name)[-1]
        assert a is not None and b is not None and abs(a - b) / a < 1e-4, name


def test_cash_caps_simultaneous_spot_trades(monkeypatch: pytest.MonkeyPatch) -> None:
    bars = rising(pb.WARMUP + 10, slope=0.0)
    for k in range(pb.WARMUP + 2, pb.WARMUP + 10):  # nothing touches stop or target for a while
        bars[k] = pb.Bar(bars[k].t, 100.0, 100.2, 99.9, 100.0, 1.0)
    monkeypatch.setattr(pb, "detect", _always({pb.WARMUP: 1.0}))

    def tight(prep: Any, i: int, symbol: str, rr: float, setups: Any = pb.SETUPS) -> list[pb.Signal]:
        if i != pb.WARMUP:
            return []
        return [pb.Signal("trend_pullback", symbol, prep.bars[i].t, 100.0, 98.5, 106.0, "x")]

    monkeypatch.setattr(pb, "detect", tight)
    last = bars[-1]
    bars.append(pb.Bar(last.t + timedelta(hours=1), 100.0, 107.0, 99.9, 106.5, 1.0))  # both hit the target
    prep = pb.prepare(bars, daily_up())
    trades = pb.simulate({"BTC/USDT": prep, "ETH/USDT": prep}, "trend_pullback", pb.PlaybookConfig(), TRADING)
    assert len(trades) == 2
    full, capped = sorted((t.money or 0.0) for t in trades)[::-1]
    assert capped < full * 0.8  # the second trade only got the cash left (≈ 59 % bound by the first)
    assert abs(trades[0].r - trades[1].r) < 1e-9


def test_noah_26_11_no_position_ties_up_more_than_its_share(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tight stop at 1 % risk wants ~66 % of the account; capped at 30 % → two trades both get 30 %."""
    bars = rising(pb.WARMUP + 10, slope=0.0)
    for k in range(pb.WARMUP + 2, pb.WARMUP + 10):
        bars[k] = pb.Bar(bars[k].t, 100.0, 100.2, 99.9, 100.0, 1.0)

    def tight(prep: Any, i: int, symbol: str, rr: float, setups: Any = pb.SETUPS) -> list[pb.Signal]:
        return (
            [pb.Signal("trend_pullback", symbol, prep.bars[i].t, 100.0, 98.5, 106.0, "x")]
            if i == pb.WARMUP
            else []
        )

    monkeypatch.setattr(pb, "detect", tight)
    last = bars[-1]
    bars.append(pb.Bar(last.t + timedelta(hours=1), 100.0, 107.0, 99.9, 106.5, 1.0))
    prep = pb.prepare(bars, daily_up())
    capped = replace(TRADING, max_position_pct=Decimal(30))
    trades = pb.simulate({"BTC/USDT": prep, "ETH/USDT": prep}, "trend_pullback", pb.PlaybookConfig(), capped)
    free = pb.simulate({"BTC/USDT": prep}, "trend_pullback", pb.PlaybookConfig(), TRADING)
    assert len(trades) == 2 and abs((trades[0].money or 0) - (trades[1].money or 0)) < 1e-9  # both 30 %
    # ~6 % gain on 30 % of the account ≈ 1.9 % — less than the uncapped 66 % position made
    assert 0.015 < (trades[0].money or 0) < (free[0].money or 0)
    assert pb.fingerprint(pb.PlaybookConfig(), capped) != pb.fingerprint(pb.PlaybookConfig(), TRADING)


def test_an_open_loss_at_the_end_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    bars = rising(pb.WARMUP + 5, slope=0.0)

    def once(prep: Any, i: int, symbol: str, rr: float, setups: Any = pb.SETUPS) -> list[pb.Signal]:
        return (
            [pb.Signal("trend_pullback", symbol, prep.bars[i].t, 100.0, 95.0, 120.0, "x")]
            if i == pb.WARMUP
            else []
        )

    monkeypatch.setattr(pb, "detect", once)
    last = bars[-1]
    bars[-1] = pb.Bar(last.t, 99.0, 99.2, 97.0, 97.5, 1.0)  # under water, stop not hit
    trades = pb.simulate(
        {"BTC/USDT": pb.prepare(bars, daily_up())}, "trend_pullback", pb.PlaybookConfig(), TRADING
    )
    assert len(trades) == 1 and trades[0].reason == "Ende" and trades[0].r < 0


def test_drawdown_follows_the_money() -> None:
    a = pb.SimTrade("x", "BTC/USDT", T0, T0 + timedelta(hours=1), -1.0, "Stop", -0.01, 0.99)
    b = pb.SimTrade("x", "ETH/USDT", T0, T0 + timedelta(hours=1), -1.0, "Stop", -0.01, 0.98)
    assert pb.stats([a, b])["max_drawdown_pct"] == pytest.approx(2.0)  # 1.0 → 0.98, not 0.9801


def test_a_period_drawdown_starts_from_the_real_balance() -> None:
    # account fell to 0.8 before the test part; one loss of 0.008 there = 1 % drawdown, not 0.8 %
    t = pb.SimTrade("x", "BTC/USDT", T0, T0 + timedelta(hours=1), -1.0, "Stop", -0.008, 0.792)
    assert pb.stats([t])["max_drawdown_pct"] == pytest.approx(1.0)


def test_no_claim_after_the_stop(tmp_path: Path) -> None:
    book = pb.SignalBook(Database(tmp_path / "s.db"), clock=lambda: T0)
    s = pb.Signal("trend_pullback", "BTC/USDT", T0, 100.0, 98.0, 104.0, "x")
    assert book.claim(s, "paper", lambda: False) is False and book.recent() == []


def test_two_reports_never_share_a_temp_file(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    pb.save_report({"schema": 1, "a": 1}, path)
    pb.save_report({"schema": 1, "a": 2}, path)
    assert pb.load_report(path) == {"schema": 1, "a": 2} and list(tmp_path.iterdir()) == [path]


def test_no_report_is_published_after_the_stop(tmp_path: Path) -> None:
    path = tmp_path / "r.json"
    assert pb.save_report({"schema": 1}, path, lambda: False) is False
    assert list(tmp_path.iterdir()) == []


def test_the_real_config_splits_the_history_70_30_by_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """6.05 (PLAN §14): the test part is the newest 30 % of the time range, from Noah's own trading.yaml."""
    cfg = pb.load_playbook_config(Path(__file__).resolve().parents[2] / "config" / "trading.yaml")
    assert cfg is not None and cfg.oos_share == pytest.approx(0.3)
    monkeypatch.setattr(pb, "fetch_bars", lambda *a, **k: rising(pb.WARMUP + 600))
    monkeypatch.setattr(pb, "prepare", lambda *a: None)
    now = datetime(2026, 11, 8, 12, tzinfo=UTC)
    _, _, cut = pb.load_history(cfg, replace(TRADING, allowlist=("BTC/USDT",)), clock=lambda: now)
    start = now - timedelta(days=cfg.backtest_days)
    assert cut == start + (now - start) * 0.7


def test_fees_cost_r_on_both_sides_and_can_reject_an_entry() -> None:
    """6.05: the backtest pays fees at entry AND exit; one that clears min R:R only without fees is out."""
    free = pb.Costs(0.0, 0.0, 0.0)
    assert pb.r_multiple(100, 90, 120, C.maker, C.maker, C) < pb.r_multiple(100, 90, 120, 0, 0, free) == 2.0
    assert pb.entry_ok(100, 90, 120, 0.0, free, 2.0) and not pb.entry_ok(100, 90, 120, C.maker, C, 2.0)
    # a market entry (taker) costs more than a limit one (maker)
    assert pb.r_multiple(100, 90, 120, C.taker, C.maker, C) < pb.r_multiple(100, 90, 120, C.maker, C.maker, C)


def test_noah_25_11_a_dust_remainder_is_no_trade_in_the_backtest_either(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The paper gate refuses less than a quarter of the normal size (25.11.: 0.00002 SOL trades) — the
    backtest skips the same signal: two trades bind ~91 % of the cash, the third would get ~20 %."""
    bars = rising(pb.WARMUP + 10, slope=0.0)
    for k in range(pb.WARMUP + 2, pb.WARMUP + 10):
        bars[k] = pb.Bar(bars[k].t, 100.0, 100.2, 99.9, 100.0, 1.0)

    def wide(prep: Any, i: int, symbol: str, rr: float, setups: Any = pb.SETUPS) -> list[pb.Signal]:
        if i != pb.WARMUP:
            return []
        return [pb.Signal("trend_pullback", symbol, prep.bars[i].t, 100.0, 98.0, 106.0, "x")]

    monkeypatch.setattr(pb, "detect", wide)
    last = bars[-1]
    bars.append(pb.Bar(last.t + timedelta(hours=1), 100.0, 107.0, 99.9, 106.5, 1.0))
    prep = pb.prepare(bars, daily_up())
    markets = {"BTC/USDT": prep, "ETH/USDT": prep, "SOL/USDT": prep}
    trades = pb.simulate(markets, "trend_pullback", pb.PlaybookConfig(), TRADING)
    assert len(trades) == 2
