"""Taktik-Backtest: exits, fees, mirror-image shorts, no proof for a loser."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from ace_core import tactic_lab as tl
from ace_core.playbook import Bar, Costs, PlaybookConfig, SimTrade, prepare

T0 = datetime(2026, 3, 2, tzinfo=UTC)
STEP = timedelta(hours=1)
FREE = Costs(0.0, 0.0, 0.0)


def bars(*rows: tuple[float, float, float, float]) -> list[Bar]:
    """(open, high, low, close) per hour; candle 0 is the signal candle (close 100), candle 1 the entry."""
    return [Bar(T0 + STEP * i, o, h, lo, c, 10.0) for i, (o, h, lo, c) in enumerate(rows)]


def flat(n: int) -> list[tuple[float, float, float, float]]:
    return [(100.0, 100.5, 99.5, 100.0)] * n


@pytest.mark.parametrize(
    ("side", "hit", "reason", "r"),
    [
        ("long", (100.0, 107.0, 99.5, 106.0), "Ziel", 2.0),
        ("long", (100.0, 100.5, 96.0, 97.0), "Stop", -1.0),
        ("short", (100.0, 100.5, 93.0, 94.0), "Ziel", 2.0),
        ("short", (100.0, 104.0, 99.5, 103.0), "Stop", -1.0),
    ],
)
def test_exits_are_symmetric_for_long_and_short(
    side: str, hit: tuple[float, float, float, float], reason: str, r: float
) -> None:
    series = bars(*flat(1), *flat(2), hit, *flat(8))  # signal, entry candle, one quiet candle, the hit
    trade, last = tl._trade(series, 0, "SOL/USDT", "pullback", side, 2.0, FREE, STEP)  # stop 1.5 x 2 = 3
    assert trade is not None
    assert (trade.reason, round(trade.r, 6), trade.setup) == (reason, r, f"pullback:{side}")
    assert last == 3


def test_time_stop_closes_at_the_last_candle_and_costs_reduce_r() -> None:
    series = bars(*flat(1), *flat(7), (100.0, 100.5, 99.5, 101.0), *flat(3))
    free, _ = tl._trade(series, 0, "X", "momentum", "long", 2.0, FREE, STEP)
    paid, last = tl._trade(series, 0, "X", "momentum", "long", 2.0, Costs(0.0008, 0.001, 0.0002), STEP)
    assert free is not None and paid is not None
    assert (free.reason, round(free.r, 4), last) == ("Zeit", round(1 / 3, 4), 8)
    assert paid.r < free.r


def test_a_gap_past_the_stop_or_the_end_of_history_is_no_trade() -> None:
    gapped = bars(*flat(1), (96.0, 96.5, 95.5, 96.0), *flat(9))
    assert tl._trade(gapped, 0, "X", "pd_sweep", "long", 2.0, FREE, STEP)[0] is None
    assert tl._trade(bars(*flat(5)), 0, "X", "pd_sweep", "long", 2.0, FREE, STEP)[0] is None


def test_previous_day_levels_use_only_complete_earlier_days() -> None:
    day = [Bar(T0 + STEP * i, 100, 100 + (i < 24) * 5, 100 - (i >= 24) * 7, 100, 1.0) for i in range(48)]
    levels = tl._prev_day_levels(day)
    assert levels[0] is None and levels[23] is None  # nothing before the first day
    assert levels[24] == levels[47] == (105.0, 100.0)  # day two sees day one only


PAID = Costs(0.0008, 0.001, 0.0002)


@pytest.mark.parametrize(
    ("side", "hit", "r"),
    [
        ("long", (100.0, 107.0, 99.5, 106.0), 1.7906),
        ("short", (100.0, 100.5, 93.0, 94.0), 1.7896),
        ("long", (100.0, 100.5, 96.0, 97.0), -1.0),
        ("short", (100.0, 104.0, 99.5, 103.0), -1.0),
    ],
)
def test_exact_r_with_fees_and_slippage(side: str, hit: tuple[float, float, float, float], r: float) -> None:
    trade, _ = tl._trade(bars(*flat(1), *flat(2), hit, *flat(8)), 0, "X", "pullback", side, 2.0, PAID, STEP)
    assert trade is not None and round(trade.r, 4) == r  # a stop is -1 R by construction of the risk


@pytest.mark.parametrize(
    ("side", "gap", "r"),
    [("long", (95.0, 96.0, 94.0, 95.0), -5 / 3), ("short", (105.0, 106.0, 104.0, 105.0), -5 / 3)],
)
def test_a_gap_through_the_stop_fills_at_the_open_not_at_the_stop(
    side: str, gap: tuple[float, float, float, float], r: float
) -> None:
    trade, _ = tl._trade(bars(*flat(1), *flat(2), gap, *flat(8)), 0, "X", "pullback", side, 2.0, FREE, STEP)
    assert trade is not None and (trade.reason, round(trade.r, 6)) == ("Stop", round(r, 6))


def test_candles_after_end_never_enter_the_result() -> None:
    n = tl.WARMUP + 200
    prep = prepare([Bar(T0 + STEP * k, 100, 100.5, 99.5, 100, 10.0) for k in range(n)], [], 200)
    start, end = T0 + STEP * tl.WARMUP, T0 + STEP * (tl.WARMUP + 100)
    kept = tl._until(prep, end)
    assert len(kept) == tl.WARMUP + 100 and kept[-1].t + STEP == end  # the candles after ``end`` are cut
    assert tl.simulate({"X": prep}, FREE, start, start) == []  # an empty window trades nothing


@pytest.mark.parametrize(("side", "sign"), [("long", 1), ("short", -1)])
def test_retest_needs_a_break_of_the_same_day_first(side: str, sign: int) -> None:
    """Bruch + Rücktest: yesterday's level broken today, then touched again and held."""

    def candle(k: int, o: float, h: float, lo: float, c: float) -> Bar:
        a, b, c2, d = (100 + sign * (x - 100) for x in (o, h, lo, c))  # the short is the mirror image
        return Bar(T0 + STEP * k, a, max(b, c2), min(b, c2), d, 10.0)

    today = (tl.WARMUP // 24 + 2) * 24  # midnight, one complete day after the warm-up
    series = [candle(k, 100, 100.5, 99.5, 100) for k in range(today + 10)]
    series[today + 3] = candle(today + 3, 101, 101.3, 100.4, 101.2)
    no_break = prepare(list(series), [], 200)
    assert ("retest", side) not in tl.detect(no_break, today + 3, tl._prev_day_levels(no_break.bars))
    series[today + 2] = candle(today + 2, 100, 101.6, 99.9, 101.5)
    broken = prepare(series, [], 200)
    assert ("retest", side) in tl.detect(broken, today + 3, tl._prev_day_levels(broken.bars))


def test_t_value_counts_a_day_once() -> None:
    day = T0
    same_day = [SimTrade("a:long", "X", day, day + STEP, 1.0, "Ziel") for _ in range(50)]
    two_days = same_day + [
        SimTrade("a:long", "X", day + timedelta(days=1), day + timedelta(days=1, hours=1), -1.0, "Stop")
    ]
    assert tl._t(same_day) is None  # one day is one sample
    assert (
        tl._t(two_days) is not None and abs(tl._t(two_days) or 0) < 1.0
    )  # 50 clones do not make it significant


GOOD = {"trades": 100, "profit_factor": 1.2, "no_losses": False, "expectancy_r": 0.2}


@pytest.mark.parametrize(
    ("test", "learn", "t", "luck", "expected"),
    [
        (GOOD, GOOD, tl.BONFERRONI_T, -0.1, []),  # every bar met exactly: proven
        ({**GOOD, "trades": 99}, GOOD, tl.BONFERRONI_T, -0.1, ["zu wenige Test-Trades (99 < 100)"]),
        ({**GOOD, "profit_factor": 1.19}, GOOD, tl.BONFERRONI_T, -0.1, ["Profit-Faktor im Test 1.19 < 1.2"]),
        (
            GOOD,
            {**GOOD, "profit_factor": 0.99},
            tl.BONFERRONI_T,
            -0.1,
            ["verliert schon im Lern-Teil (PF 0.99)"],
        ),
        (GOOD, GOOD, 2.0, -0.1, [f"t-Wert im Test 2.00 < {tl.BONFERRONI_T} ({tl.LOOKS} Blicke)"]),
        (
            GOOD,
            GOOD,
            tl.BONFERRONI_T,
            0.16,
            ["nicht besser als der Zufall (Kontrolle mit gleichen Kosten)"],
        ),  # 0.2 < 0.16 + 0.05
        (
            GOOD,
            GOOD,
            tl.BONFERRONI_T,
            None,
            ["nicht besser als der Zufall (Kontrolle mit gleichen Kosten)"],
        ),  # fails closed
    ],
)
def test_the_proof_gate_rejects_each_failing_bar_alone(
    test: dict[str, Any], learn: dict[str, Any], t: float, luck: float | None, expected: list[str]
) -> None:
    got = tl.judge_tactic(learn, test, t, PlaybookConfig(min_trades_oos=100), luck)
    assert [w.split(" ← ")[0] for w in got] == expected


def test_the_bonferroni_bound_covers_every_variant() -> None:
    assert tl.LOOKS == 140 and 3.3 < tl.BONFERRONI_T < 3.6


LIMIT_FILL = (100.5, 101.0, 99.5, 100.5)  # opens above the limit at 100, trades down through it


def test_limit_entry_fills_at_the_signal_close_with_the_maker_fee() -> None:
    series = bars(*flat(1), LIMIT_FILL, (100.0, 107.0, 99.5, 106.0), *flat(8))
    trade, _ = tl._trade(series, 0, "X", "pullback", "long", 2.0, PAID, STEP, True)
    assert trade is not None and (trade.reason, round(trade.r, 4)) == (
        "Ziel",
        1.8256,
    )  # entry 100, fee 0.08 %


def test_limit_entry_never_filled_is_no_trade_and_the_fill_candle_cannot_hit_the_target() -> None:
    assert (
        tl._trade(
            bars(*flat(1), (101.0, 102.0, 100.5, 101.0), *flat(9)),
            0,
            "X",
            "pd_break",
            "long",
            2.0,
            FREE,
            STEP,
            True,
        )[0]
        is None
    )
    wide = (100.5, 107.0, 99.5, 100.5)  # fills AND touches the target in one candle: order unknown, no target
    trade, _ = tl._trade(bars(*flat(1), wide, *flat(9)), 0, "X", "pd_break", "long", 2.0, FREE, STEP, True)
    assert trade is not None and trade.reason == "Zeit"
    short_fill = (99.5, 100.5, 99.0, 99.5)  # mirror: opens under the limit, trades up through it
    trade, _ = tl._trade(
        bars(*flat(1), short_fill, (100.0, 100.5, 93.0, 94.0), *flat(8)),
        0,
        "X",
        "pd_break",
        "short",
        2.0,
        FREE,
        STEP,
        True,
    )
    assert trade is not None and (trade.reason, round(trade.r, 6)) == ("Ziel", 2.0)


def test_the_time_stop_is_eight_hours_on_any_candle_length() -> None:
    four = timedelta(hours=4)
    rows = [Bar(T0 + four * k, 100, 100.5, 99.5, 100, 10.0) for k in range(6)]
    trade, last = tl._trade(rows, 0, "X", "momentum", "long", 2.0, FREE, four)
    assert trade is not None and last == 2 and trade.exit_at - trade.entry_at == four * 2  # 2 candles of 4 h


@pytest.mark.parametrize(
    ("side", "funding", "ok"),
    [
        ("long", 0.5, True),
        ("long", 1.0, True),
        ("long", 1.5, False),  # a crowded long market: no long
        ("short", 1.5, True),
        ("short", 0.5, False),
        ("long", None, False),  # unknown funding fails closed
        ("short", None, False),
    ],
)
def test_the_funding_overlay_goes_against_the_crowd_and_fails_closed(
    side: str, funding: float | None, ok: bool
) -> None:
    assert tl.fund_ok(side, funding) is ok


def test_the_looks_count_every_variant_and_every_session_slice() -> None:
    slices = len(tl.SESSIONS) * len(tl.SESSION_VARIANTS)
    assert tl.LOOKS == len(tl.TACTICS) * len(tl.SIDES) * (len(tl.VARIANTS) + slices) == 140


def test_a_session_keeps_only_trades_entered_in_its_utc_hours() -> None:
    def at(h: int) -> Any:
        return SimpleNamespace(entry_at=datetime(2026, 1, 1, h, 30, tzinfo=UTC))

    got = tl.in_session([at(0), at(7), at(8), at(23)], tl.SESSIONS["asien"])
    assert [t.entry_at.hour for t in got] == [0, 7]
