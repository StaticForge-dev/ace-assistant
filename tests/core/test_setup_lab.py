"""Setup-Forscher: the model proposes, only the code judges, paper only."""

from __future__ import annotations

import json
import math
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core import playbook as pb
from ace_core import setup_lab as lab
from ace_core.trading import TradingConfig, TradingError
from ace_kernel.db import Database

NOW = datetime(2026, 10, 6, 10, 0, tzinfo=UTC)
CUT = NOW - timedelta(days=100)
TRADING = TradingConfig(session=None)
CONDITIONS = [{"a": "close", "op": ">", "b": "ema20"}, {"a": "rsi14", "op": "<", "b": "const", "x": 40}]
GOOD = {"name": "Dip im Trend", "why": "kurz", "conditions": CONDITIONS, "stop_atr": 1.5, "rr": 2}


def answer(*rules: dict[str, Any]) -> str:
    return json.dumps({"rules": list(rules)})


def rising(n: int, start: datetime, step: timedelta, slope: float = 0.1) -> list[pb.Bar]:
    return [
        pb.Bar(start + step * i, 100 + slope * i - 0.05, 100 + slope * i + 0.3, 100 + slope * i - 0.3,
               100 + slope * i, 10.0)
        for i in range(n)
    ]  # fmt: skip


def prepared(n: int = pb.WARMUP + 60) -> pb.Prepared:
    start = NOW - timedelta(hours=n)
    daily = rising(260, start - timedelta(days=260), timedelta(days=1), 1.0)
    return pb.prepare(rising(n, start, timedelta(hours=1)), daily)


def trades(results: list[float], entry: datetime) -> list[pb.SimTrade]:
    return [
        pb.SimTrade("x", "BTC/USDT", entry + timedelta(hours=i), entry + timedelta(hours=i + 1), r, "Ziel")
        for i, r in enumerate(results)
    ]


def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *reply: str) -> tuple[lab.SetupLab, list[str]]:
    monkeypatch.setattr(lab, "load_history", lambda *a, **k: ({}, {}, CUT))
    prompts: list[str] = []
    replies = iter(reply)

    def ask(text: str, go: Any) -> str:
        prompts.append(text)
        return next(replies)

    return (
        lab.SetupLab(
            Database(tmp_path / "lab.db"),
            cfg=pb.PlaybookConfig,
            trading=lambda: TRADING,
            ask=ask,
            clock=lambda: NOW,
        ),
        prompts,
    )


def simulated(monkeypatch: pytest.MonkeyPatch, learn: list[float], test: list[float]) -> None:
    both = trades(learn, CUT - timedelta(days=30)) + trades(test, CUT + timedelta(days=1))
    monkeypatch.setattr(lab, "simulate", lambda *a, **k: both)


WINNER = ([1.0, 1.0, -0.5] * 20, [1.0, 2.0, -0.5, 1.5] * 25)


def test_only_the_small_language_gets_through() -> None:
    rule = lab.parse_rules("Hier: " + answer(GOOD) + " Fertig.")[0]
    assert rule.stop_atr == 1.5 and rule.conditions[1].x == 40
    for broken in (
        {**GOOD, "conditions": [{"a": "os.system", "op": ">", "b": "close"}, CONDITIONS[1]]},
        {**GOOD, "conditions": [{"a": "close", "op": "==", "b": "open"}, CONDITIONS[1]]},
        {**GOOD, "conditions": CONDITIONS[:1]},  # one comparison is no setup
        {**GOOD, "conditions": CONDITIONS * 3},
        {**GOOD, "stop_atr": 0.1},
        {**GOOD, "rr": True},
        {**GOOD, "rr": float("inf")},
        {**GOOD, "conditions": [{"a": "close", "op": ">", "b": "open", "x": 1e9}, CONDITIONS[1]]},
    ):
        assert lab.parse_rules(answer(broken)) == []
    assert lab.parse_rules("kein JSON") == [] and lab.parse_rules("") == []
    assert len(lab.parse_rules(answer(*[{**GOOD, "rr": 1.5 + i / 10} for i in range(9)]))) == lab.MAX_RULES


def test_a_new_name_is_the_same_rule_and_text_is_cleaned() -> None:
    rule = lab.parse_rules(answer({**GOOD, "name": "x\n<script>"}))[0]
    assert rule.id == lab.parse_rules(answer(GOOD))[0].id
    assert "<" not in rule.name and "\n" not in rule.name


def test_the_detector_uses_nothing_after_the_candle() -> None:
    prep = prepared()
    rule = lab.parse_rules(answer({**GOOD, "conditions": [
        {"a": "close", "op": ">", "b": "ema20"}, {"a": "high", "op": ">", "b": "high_24"},
    ]}))[0]  # fmt: skip
    detector = lab.Detector(rule)
    i = len(prep.bars) - 5
    signal = detector(prep, i, "BTC/USDT")[0]
    assert signal.bar_open == prep.bars[i].t and signal.stop < signal.entry_ref < signal.target
    shorter = pb.Prepared(
        prep.bars[: i + 1], prep.ema20[: i + 1], prep.ema50[: i + 1], prep.ema200[: i + 1],
        prep.atr14[: i + 1], prep.vol20[: i + 1], prep.regime[: i + 1],
    )  # fmt: skip
    assert lab.Detector(rule)(shorter, i, "BTC/USDT") == [signal]
    prep.regime[i] = False
    assert detector(prep, i, "BTC/USDT") == []  # defence first


def test_rsi_stays_right_when_prepared_objects_alternate() -> None:
    rule = lab.parse_rules(answer({**GOOD, "conditions": [
        {"a": "rsi14", "op": ">", "b": "const", "x": 50}, {"a": "close", "op": ">", "b": "ema20"},
    ]}))[0]  # fmt: skip
    detector = lab.Detector(rule)
    up = prepared()
    i = len(up.bars) - 1
    falling = rising(len(up.bars), up.bars[0].t, timedelta(hours=1), slope=-0.01)
    down = pb.Prepared(falling, up.ema20, up.ema50, up.ema200, up.atr14, up.vol20, up.regime)
    assert detector(up, i, "A") and not detector(down, i, "B") and detector(up, i, "A")


def student_tail(t: float, v: int, steps: int = 40_000) -> float:
    """P(T > t), Simpson over the density: the exact value the bar is checked against."""
    log_c = math.lgamma((v + 1) / 2) - math.lgamma(v / 2) - 0.5 * math.log(v * math.pi)

    def density(x: float) -> float:
        return math.exp(log_c - (v + 1) / 2 * math.log1p(x * x / v))

    width = 400.0 / steps
    total = density(t) + density(t + 400.0)
    for i in range(1, steps):
        total += (4 if i % 2 else 2) * density(t + i * width)
    return total * width / 3


def test_the_bar_is_never_under_the_exact_student_quantile() -> None:
    allowed = lab.ALPHA / lab.LOOK_BUDGET
    for trades_n in (20, 25, 50, 200, 2000):
        bar = lab.required_t(trades_n)
        assert student_tail(bar, trades_n - 1) <= allowed  # the gate can only be stricter than promised
        assert student_tail(bar - 0.05, trades_n - 1) > allowed  # and not far off
    assert lab.required_t(20) > lab.required_t(2000) > 3.3
    assert lab.t_value(trades([1.0], NOW)) == 0.0


def test_the_budget_ends_the_search(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    simulated(monkeypatch, *WINNER)
    monkeypatch.setattr(lab, "LOOK_BUDGET", lab.PRIOR_TESTS)
    desk, prompts = make(tmp_path, monkeypatch, answer(GOOD))
    assert "Budget" in desk.run(lambda: True)[0] and prompts == []


def test_the_same_rule_in_other_words_is_the_same_rule() -> None:
    swapped = [{"a": "ema20", "op": "<", "b": "close"}, CONDITIONS[1]]
    reordered = [CONDITIONS[1], CONDITIONS[0]]
    first = lab.parse_rules(answer(GOOD))[0].id
    assert lab.parse_rules(answer({**GOOD, "conditions": swapped}))[0].id == first
    assert lab.parse_rules(answer({**GOOD, "conditions": reordered}))[0].id == first
    twice = [*CONDITIONS, CONDITIONS[0]]
    both_ways = [*CONDITIONS, {"a": "ema20", "op": "<", "b": "close"}]
    same_side = [{"a": "close", "op": ">", "b": "close"}, CONDITIONS[1]]
    for conditions in (twice, both_ways, same_side):
        assert lab.parse_rules(answer({**GOOD, "conditions": conditions})) == []


def test_a_giant_number_from_the_model_is_dropped_not_fatal() -> None:
    assert lab.parse_rules('{"rules": [{"conditions": [], "stop_atr": 1' + "0" * 400 + "}]}") == []
    assert lab.parse_rules("[" * 100_000 + "{}") == []


def test_the_boundary_stays_and_candidates_never_touch_a_test_candle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []

    def simulate(preps: dict[str, pb.Prepared], *a: Any, **k: Any) -> list[pb.SimTrade]:
        seen.append(len(preps["X"].bars))
        return []

    monkeypatch.setattr(lab, "simulate", simulate)
    extra = lab.EXTRA_WARMUP  # fetched for 4h candles, dropped again for the 1h rules
    full = prepared(pb.WARMUP + 60 + extra)
    desk, _ = make(tmp_path, monkeypatch, answer(GOOD), answer({**GOOD, "rr": 3}))
    boundary = full.bars[extra + pb.WARMUP].t
    monkeypatch.setattr(lab, "load_history", lambda *a, **k: ({"X": full}, {}, boundary))
    desk.run(lambda: True)
    assert seen == [pb.WARMUP]  # the candle that closes at the boundary is the last one
    desk._clock = lambda: NOW + timedelta(days=2)
    later = full.bars[extra + pb.WARMUP + 30].t
    monkeypatch.setattr(lab, "load_history", lambda *a, **k: ({"X": full}, {}, later))
    desk.run(lambda: True)
    assert seen == [pb.WARMUP, pb.WARMUP]  # the newer split moves nothing


def test_a_crash_during_the_look_uses_it_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    both = trades(WINNER[0], CUT - timedelta(days=30))
    calls = iter([both])

    def simulate(*a: Any, **k: Any) -> list[pb.SimTrade]:
        found = next(calls, None)
        if found is None:
            raise OSError("Absturz im Test")
        return found

    monkeypatch.setattr(lab, "simulate", simulate)
    desk, _ = make(tmp_path, monkeypatch, answer(GOOD))
    with pytest.raises(OSError):
        desk.run(lambda: True)
    assert desk.tests_so_far() == lab.PRIOR_TESTS + 1
    state = desk._db.query("SELECT state FROM setup_lab_rules")[0]["state"]
    assert state == "im_test" and desk.passed(pb.fingerprint(pb.PlaybookConfig(), TRADING)) == []


def test_a_rule_that_trades_like_an_earlier_one_gets_no_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulated(monkeypatch, *WINNER)
    desk, _ = make(tmp_path, monkeypatch, answer(GOOD), answer({**GOOD, "rr": 3}))
    desk.run(lambda: True)
    desk._clock = lambda: NOW + timedelta(days=2)
    assert "keine besteht" in desk.run(lambda: True)[0]
    assert desk.tests_so_far() == lab.PRIOR_TESTS + 1


def test_a_rule_that_clears_everything_trades_paper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    simulated(monkeypatch, *WINNER)
    desk, _ = make(tmp_path, monkeypatch, answer(GOOD))
    assert desk.run(lambda: True) == ["Regel „Dip im Trend“ hat bestanden und läuft jetzt auf Paper."]
    made_under = pb.fingerprint(pb.PlaybookConfig(), TRADING)
    assert [r.name for r in desk.passed(made_under)] == ["Dip im Trend"]
    assert desk.tests_so_far() == lab.PRIOR_TESTS + 1
    assert desk.passed("other-rules") == []  # the risk rules changed: the pass no longer counts


def test_a_failed_test_is_final_and_never_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulated(monkeypatch, WINNER[0], [1.0, -1.0] * 30)
    desk, prompts = make(tmp_path, monkeypatch, answer(GOOD), answer({**GOOD, "name": "Anderer Name"}))
    assert "durch" in desk.run(lambda: True)[0]
    assert desk.passed(pb.fingerprint(pb.PlaybookConfig(), TRADING)) == []
    assert desk.tests_so_far() == lab.PRIOR_TESTS + 1
    desk._clock = lambda: NOW + timedelta(days=2)
    assert desk.run(lambda: True) == ["keine neue gültige Regel."]  # same content: no second look
    assert desk.tests_so_far() == lab.PRIOR_TESTS + 1 and len(prompts) == 2


def test_claude_never_sees_the_test_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    simulated(monkeypatch, WINNER[0], [7.77, 6.5] * 15)
    desk, prompts = make(tmp_path, monkeypatch, answer(GOOD), answer({**GOOD, "rr": 3}))
    assert "bestanden" in desk.run(lambda: True)[0]
    desk._clock = lambda: NOW + timedelta(days=2)
    desk.run(lambda: True)
    assert "stop_atr" in prompts[1] and "7.77" not in prompts[1]
    assert "bestanden" not in prompts[1] and "durchgefallen" not in prompts[1]


def test_only_the_learning_part_decides_who_gets_the_look(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    simulated(monkeypatch, [1.0, -1.0] * 30, WINNER[1])  # brilliant in the test, nothing while learning
    desk, _ = make(tmp_path, monkeypatch, answer(GOOD))
    assert desk.run(lambda: True) == ["1 Regeln geprüft, keine besteht den Lern-Teil."]
    assert desk.tests_so_far() == lab.PRIOR_TESTS


def test_the_clock_runs_weekly_noah_daily(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    simulated(monkeypatch, *WINNER)
    desk, prompts = make(tmp_path, monkeypatch, answer(GOOD), "{}", "{}")
    desk.run_day()
    assert desk.run_day() == [] and desk.run(lambda: True) == [] and len(prompts) == 1
    desk._clock = lambda: NOW + timedelta(days=2)
    assert desk.run_day() == []
    assert desk.run(lambda: True) == ["keine neue gültige Regel."]
    desk._clock = lambda: NOW + timedelta(days=9)
    assert desk.run_day() == ["keine neue gültige Regel."]


def test_noah_hears_when_the_next_round_may_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """22.11. live check: „Such neue Setups“ said „läuft“ while the daily lock held."""
    simulated(monkeypatch, *WINNER)
    desk, _ = make(tmp_path, monkeypatch, answer(GOOD))
    assert desk.next_asked() is None  # no round yet: now
    desk.run(lambda: True)
    assert desk.next_asked() == NOW + lab.EVERY_ASKED
    desk._clock = lambda: NOW + lab.EVERY_ASKED
    assert desk.next_asked() is None


def test_a_round_the_pc_crash_killed_before_claude_does_not_lock_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """23.11.: the PC crashed a minute into a round (candles still loading) — it stayed „running“ and locked
    Noah's „Such neue Setups“ for a day. Dead + never asked Claude → no longer counts; asked → counts."""
    simulated(monkeypatch, *WINNER)
    desk, prompts = make(tmp_path, monkeypatch, answer(GOOD), "{}")

    def dead(ago: timedelta, asked: bool | None) -> None:
        with desk._db.transaction() as conn:
            conn.execute("DELETE FROM setup_lab_rounds")
            started = lab.to_wire(NOW - ago)
            conn.execute(
                "INSERT INTO setup_lab_rounds (started_at, state, asked_at) VALUES (?, 'running', ?)",
                (started, None if asked is None else started if asked else ""),
            )

    dead(lab.STALE + timedelta(hours=3), asked=None)  # older code wrote no marker: unknown, counts (Codex r1)
    assert desk.run(lambda: True) == [] and prompts == []
    dead(timedelta(minutes=10), asked=False)  # may still be loading candles: holds the lock
    assert desk.next_asked() == NOW - timedelta(minutes=10) + lab.EVERY_ASKED
    assert desk.run(lambda: True) == [] and prompts == []
    dead(lab.STALE + timedelta(minutes=1), asked=True)  # Claude was asked: Abo time, counts
    assert desk.next_asked() is not None and desk.run(lambda: True) == [] and prompts == []
    marked = desk._db.query("SELECT state, note FROM setup_lab_rounds")[0]
    assert marked["state"] == "abgebrochen" and "abgestürzt" in marked["note"]
    dead(lab.STALE + timedelta(minutes=1), asked=False)
    assert "abgestürzt" in desk.items("x")[0]["detail"]  # the window never shows a dead round as running
    assert desk.next_asked() is None
    assert desk.run(lambda: True) != [] and len(prompts) == 1
    rows = desk._db.query("SELECT state, asked_at FROM setup_lab_rounds ORDER BY id")
    assert [r["state"] for r in rows] == ["abgebrochen", "done"] and rows[1]["asked_at"] == lab.to_wire(NOW)
    assert desk.run(lambda: True) == []  # and the new round holds the day as before


def test_a_round_declared_dead_never_asks_claude_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex r1: a round stalled past STALE, another process declared it dead and took the day — when the old
    worker wakes up it must not ask Claude as well, and its end must not overwrite „abgebrochen“."""
    simulated(monkeypatch, *WINNER)
    desk, prompts = make(tmp_path, monkeypatch, answer(GOOD))
    real = lab.load_history

    def stalls(*a: Any, **k: Any) -> Any:
        with desk._db.transaction() as conn:  # meanwhile: the other process's claim
            conn.execute("UPDATE setup_lab_rounds SET state='abgebrochen'")
        return real(*a, **k)

    monkeypatch.setattr(lab, "load_history", stalls)
    with pytest.raises(TradingError):
        desk.run(lambda: True)
    assert prompts == []
    assert desk._db.query("SELECT state FROM setup_lab_rounds")[0]["state"] == "abgebrochen"


def test_a_stop_ends_the_round_without_a_look(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    simulated(monkeypatch, *WINNER)
    desk, _ = make(tmp_path, monkeypatch, answer(GOOD))
    with pytest.raises(TradingError):
        desk.run(lambda: False)
    assert desk.tests_so_far() == lab.PRIOR_TESTS
    last = desk._db.query("SELECT state FROM setup_lab_rounds")[0]
    assert last["state"] == "failed"


def test_momentum_volatility_and_time_features_use_only_earlier_candles() -> None:
    """21.11.: nine candle-pattern rules failed — the language had nothing for multi-day momentum, a waking
    volatility or the session. New features, each from candles BEFORE the signal candle (its hour from its
    own open time); hour/weekday only against a number."""
    prep = prepared()
    i = len(prep.bars) - 5
    rule = lab.parse_rules(answer({**GOOD, "conditions": [
        {"a": "close", "op": ">", "b": "close_168", "x": 1.01},
        {"a": "atr", "op": "<", "b": "atr_avg120", "x": 2.0},
        {"a": "hour", "op": ">", "b": "const", "x": -1},
        {"a": "weekday", "op": "<", "b": "const", "x": 7},
    ]}))[0]  # fmt: skip
    detector = lab.Detector(rule)
    bar = prep.bars[i]
    assert detector._value(prep, i, "close_24") == prep.bars[i - 24].c  # noqa: SLF001
    assert detector._value(prep, i, "close_168") == prep.bars[i - 168].c  # noqa: SLF001
    atrs = [a for a in prep.atr14[i - 120 : i] if a is not None]
    assert detector._value(prep, i, "atr_avg120") == pytest.approx(sum(atrs) / len(atrs))  # noqa: SLF001
    assert detector._value(prep, i, "hour") == bar.t.hour  # noqa: SLF001
    assert detector._value(prep, i, "weekday") == bar.t.weekday()  # noqa: SLF001
    signal = detector(prep, i, "BTC/USDT")
    shorter = pb.Prepared(
        prep.bars[: i + 1], prep.ema20[: i + 1], prep.ema50[: i + 1], prep.ema200[: i + 1],
        prep.atr14[: i + 1], prep.vol20[: i + 1], prep.regime[: i + 1],
    )  # fmt: skip
    assert signal and lab.Detector(rule)(shorter, i, "BTC/USDT") == signal  # nothing after the candle
    for mixed in ({"a": "hour", "op": ">", "b": "close"}, {"a": "close", "op": ">", "b": "weekday"}):
        assert lab.parse_rules(answer({**GOOD, "conditions": [mixed, CONDITIONS[1]]})) == []
    text = lab.prompt(pb.PlaybookConfig(), TRADING, [])
    assert "close_168" in text and "atr_avg120" in text and "hour" in text and "UTC" in text


def test_four_hour_candles_are_built_from_complete_utc_buckets_only() -> None:
    prep = prepared(pb.WARMUP + 60)
    four = pb.coarser(prep, 4)
    assert four.step == timedelta(hours=4) and all(b.t.hour % 4 == 0 for b in four.bars)
    first = next(k for k, b in enumerate(prep.bars) if b.t.hour % 4 == 0)
    chunk, bar = prep.bars[first : first + 4], four.bars[0]
    assert (bar.t, bar.o, bar.c) == (chunk[0].t, chunk[0].o, chunk[-1].c)
    assert bar.h == max(b.h for b in chunk) and bar.l == min(b.l for b in chunk)
    assert bar.v == sum(b.v for b in chunk) and four.regime[0] == prep.regime[first + 3]
    holed = pb.Prepared(
        prep.bars[:first + 2] + prep.bars[first + 3 :], prep.ema20, prep.ema50, prep.ema200, prep.atr14,
        prep.vol20, prep.regime[:first + 2] + prep.regime[first + 3 :],
    )  # fmt: skip
    assert pb.coarser(holed, 4).bars[0].t == chunk[0].t + timedelta(hours=4)  # a gap drops its bucket


def test_a_four_hour_rule_fires_only_on_four_hour_candles_and_names_their_last_hour() -> None:
    prep = prepared(4 * (pb.WARMUP + 60))
    four = pb.coarser(prep, 4)
    rule = lab.parse_rules(answer({**GOOD, "tf": "4h", "conditions": [
        {"a": "close", "op": ">", "b": "ema20"}, {"a": "high", "op": ">", "b": "high_24"},
    ]}))[0]  # fmt: skip
    i = len(four.bars) - 2
    signal = lab.Detector(rule)(four, i, "BTC/USDT")[0]
    assert signal.bar_open == four.bars[i].t + timedelta(hours=3)  # „+1 h“ = the 4h candle's close
    assert lab.Detector(rule)(prep, len(prep.bars) - 2, "BTC/USDT") == []  # never on hourly candles
    hourly = lab.parse_rules(answer({**GOOD, "conditions": rule_conditions(rule)}))[0]
    assert lab.Detector(hourly)(four, i, "BTC/USDT") == []  # and a 1h rule never on 4h candles
    free = TradingConfig(session=None, fee_pct=0, maker_fee_pct=0)  # calm test candles: fees fail the gate
    trades = pb.simulate({"BTC/USDT": four}, rule.setup, pb.PlaybookConfig(), free, lab.Detector(rule))
    assert trades and all(t.exit_at.hour % 4 == 0 for t in trades)  # a 4h candle's close


def rule_conditions(rule: lab.Rule) -> list[dict[str, Any]]:
    return [{"a": c.a, "op": c.op, "b": c.b, "x": c.x} for c in rule.conditions]


def test_the_candle_length_is_part_of_the_rule_and_old_ids_stay() -> None:
    plain = lab.parse_rules(answer(GOOD))[0]
    assert plain.tf == "1h" and lab.parse_rules(answer({**GOOD, "tf": "1h"}))[0].id == plain.id
    four = lab.parse_rules(answer({**GOOD, "tf": "4h"}))[0]
    assert four.tf == "4h" and four.id != plain.id
    assert lab.parse_rules(answer({**GOOD, "tf": "1d"})) == []  # only what the lab can test
    assert lab.rule_from_json(json.dumps(asdict(four))) == four
    assert lab.rule_from_json(json.dumps({k: v for k, v in asdict(plain).items() if k != "tf"})) == plain
    assert '"tf"' in lab.prompt(pb.PlaybookConfig(), TRADING, [])


def test_the_scan_shows_a_four_hour_rule_the_candle_that_has_just_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[timedelta, datetime]] = []
    hourly = rising(4 * (pb.WARMUP + 50), NOW - timedelta(hours=4 * (pb.WARMUP + 50)), timedelta(hours=1))
    daily = rising(260, NOW - timedelta(days=260), timedelta(days=1), 1.0)
    monkeypatch.setattr(pb, "fetch_bars", lambda s, tf, a, b, **k: hourly if tf == "1h" else daily)

    def extra(prep: pb.Prepared, i: int, symbol: str) -> list[pb.Signal]:
        seen.append((prep.step, prep.bars[i].t))
        return []

    assert NOW.hour % 4 == 2  # 10:00 UTC: no 4h candle has just closed
    pb.scan("BTC/USDT", pb.PlaybookConfig(), set(), extra=extra, coarse=True, clock=lambda: NOW)
    assert [s for s, _ in seen] == [timedelta(hours=1)]
    seen.clear()
    later = NOW + timedelta(hours=2)  # 12:00 UTC: the 08:00 candle has just closed
    hourly += rising(2, NOW, timedelta(hours=1), 0.1)
    pb.scan("BTC/USDT", pb.PlaybookConfig(), set(), extra=extra, coarse=True, clock=lambda: later)
    assert seen == [
        (timedelta(hours=1), later - timedelta(hours=1)),
        (timedelta(hours=4), later - timedelta(hours=4)),
    ]


def test_four_hour_rules_get_their_own_warmup_and_hourly_rules_their_usual_window() -> None:
    """Codex 21.11.: with only WARMUP hours before the window, 4h candles lost ~125 days of research."""
    full = prepared(pb.WARMUP + 60 + lab.EXTRA_WARMUP)
    four_rule = lab.parse_rules(answer({**GOOD, "tf": "4h"}))[0]
    split = lab._by_timeframe({"X": full}, [four_rule])  # noqa: SLF001
    assert len(split["1h"]["X"].bars) == pb.WARMUP + 60  # exactly what a 1h rule always had
    assert split["1h"]["X"].bars[0].t == full.bars[lab.EXTRA_WARMUP].t
    assert len(split["4h"]["X"].bars) >= (pb.WARMUP + 60 + lab.EXTRA_WARMUP) // 4 - 1
    assert "4h" not in lab._by_timeframe({"X": full}, [lab.parse_rules(answer(GOOD))[0]])  # noqa: SLF001


def _ms(t: datetime) -> int:
    return int(t.timestamp() * 1000)


def test_fetch_funding_pages_in_basis_points_and_refuses_nonsense() -> None:
    t0 = NOW - timedelta(days=1)
    rows = [{"fundingTime": _ms(t0 + timedelta(hours=8 * i)) + 2, "fundingRate": "0.0001"} for i in range(3)]
    urls: list[str] = []

    def fetch(url: str, timeout_s: float = 10.0) -> bytes:
        urls.append(url)
        return json.dumps(rows if len(urls) == 1 else []).encode()

    got = pb.fetch_funding("BTC/USDT", t0, NOW, fetch=fetch)
    assert [round(bps, 6) for _t, bps in got] == [1.0, 1.0, 1.0] and "fapi.binance.com" in urls[0]
    assert len(urls) == 1  # a short page is the last one
    error = {"code": -1003, "msg": "Too many requests"}
    for bad in (
        {"fundingTime": _ms(t0), "fundingRate": "0.5"},
        {"fundingTime": "x", "fundingRate": "0"},
        error,
    ):
        page = json.dumps(bad if bad is error else [bad]).encode()
        with pytest.raises(TradingError):
            pb.fetch_funding("BTC/USDT", t0, NOW, fetch=lambda url, timeout_s=10.0, p=page: p)


def test_funding_is_known_only_after_its_settlement_and_goes_stale() -> None:
    prep = prepared(pb.WARMUP + 60)
    last = prep.bars[-1]
    closed = last.t + prep.step
    rates = [(closed - timedelta(hours=9), 2.0), (closed - timedelta(hours=1), 3.0), (closed, 9.0)]
    funded = pb.with_funding(prep, rates)
    assert funded.funding[-1] == 3.0  # the settlement right at the close counts for the NEXT candle
    assert funded.funding[0] is None  # nothing within a day before the first candle
    old = pb.with_funding(prep, [(closed - timedelta(hours=25), 5.0)])
    assert old.funding[-1] is None  # stale: unknown, never an old value


def test_four_hour_candles_carry_the_funding_of_their_last_hour() -> None:
    prep = prepared(pb.WARMUP + 60)
    funded = pb.with_funding(prep, [(b.t + timedelta(minutes=30), float(k)) for k, b in enumerate(prep.bars)])
    four = pb.coarser(funded, 4)
    assert len(four.funding) == len(four.bars)
    k = next(i for i, b in enumerate(funded.bars) if b.t == four.bars[-1].t)
    assert four.funding[-1] == funded.funding[k + 3]


def test_funding_rule_only_against_a_number_and_silent_without_data() -> None:
    raw = {**GOOD, "conditions": [*CONDITIONS[:1], {"a": "funding", "op": "<", "b": "const", "x": 0.5}]}
    rule = lab.parse_rules(answer(raw))[0]
    assert rule.uses_positioning and not lab.parse_rules(answer(GOOD))[0].uses_positioning
    vs_price = {**GOOD, "conditions": [*CONDITIONS[:1], {"a": "funding", "op": "<", "b": "close", "x": 1}]}
    assert lab.parse_rules(answer(vs_price)) == []
    prep = prepared(pb.WARMUP + 60)
    i = len(prep.bars) - 1
    assert lab.Detector(rule)(prep, i, "BTC/USDT") == []  # funding not loaded → no signal
    closed = prep.bars[i].t + prep.step
    low = pb.with_funding(prep, [(closed - timedelta(hours=2), 0.1)])
    high = pb.with_funding(prep, [(closed - timedelta(hours=2), 1.0)])
    assert len(lab.Detector(rule)(low, i, "BTC/USDT")) == 1 and lab.Detector(rule)(high, i, "BTC/USDT") == []
    assert len(lab._drop(low, 10).funding) == len(lab._drop(low, 10).bars)  # noqa: SLF001
    assert "funding" in lab.prompt(pb.PlaybookConfig(), TRADING, [])


def test_fetch_open_interest_follows_bybit_cursor_and_refuses_nonsense() -> None:
    t0 = NOW - timedelta(days=2)

    def page(rows: list[tuple[datetime, str]], cursor: str = "") -> bytes:
        items = [{"openInterest": v, "timestamp": str(_ms(t))} for t, v in rows]
        return json.dumps({"retCode": 0, "result": {"list": items, "nextPageCursor": cursor}}).encode()

    newer = [(t0 + timedelta(hours=8), "120"), (t0 + timedelta(hours=4), "110")]
    pages = iter([page(newer, "lastid%3D7%26lasttime%3D1"), page([(t0, "100")])])
    urls: list[str] = []

    def fetch(url: str, timeout_s: float = 10.0) -> bytes:
        urls.append(url)
        return next(pages)

    got = pb.fetch_open_interest("BTC/USDT", t0, NOW, fetch=fetch)
    assert [v for _t, v in got] == [100.0, 110.0, 120.0]  # oldest first, whatever order Bybit pages in
    assert "api.bybit.com" in urls[0] and "&cursor=lastid%3D7%26lasttime%3D1" in urls[1]
    broken = [
        json.dumps({"retCode": 10001, "retMsg": "bad"}).encode(),
        page([(t0, "0")]),
        page([(t0, "100")], "x&symbol=EVIL"),  # a cursor is never a way to change the URL
        page([], "lastid%3D7"),  # an empty page that says „more“ is no end of the data (Codex)
        json.dumps({"retCode": 0, "result": {"list": [], "nextPageCursor": 0}}).encode(),
    ]
    for body in broken:
        with pytest.raises(TradingError):
            pb.fetch_open_interest("BTC/USDT", t0, NOW, fetch=lambda url, timeout_s=10.0, b=body: b)


def test_open_interest_rule_only_against_open_interest() -> None:
    rising_oi = {"a": "oi", "op": ">", "b": "oi_24", "x": 1.1}
    rule = lab.parse_rules(answer({**GOOD, "conditions": [*CONDITIONS[:1], rising_oi]}))[0]
    assert rule.uses_positioning
    for wrong in ({"a": "oi", "op": ">", "b": "close"}, {"a": "oi", "op": ">", "b": "const", "x": 5}):
        assert lab.parse_rules(answer({**GOOD, "conditions": [*CONDITIONS[:1], wrong]})) == []
    prep = prepared(pb.WARMUP + 60)
    i = len(prep.bars) - 1
    assert lab.Detector(rule)(prep, i, "BTC/USDT") == []  # not loaded → silent
    base = prep.bars[i].t + prep.step
    snaps = sorted((base - timedelta(hours=k + 1), 100.0 + (60 - k)) for k in range(60))  # +1 coin per hour
    grown = pb.with_open_interest(prep, snaps)
    assert grown.oi[i] == 160.0 and grown.oi[i - 24] == 136.0
    assert len(lab.Detector(rule)(grown, i, "BTC/USDT")) == 1  # 160 > 136 × 1.1
    flat = pb.with_open_interest(prep, [(t, 100.0) for t, _v in snaps])
    assert lab.Detector(rule)(flat, i, "BTC/USDT") == []
    assert len(lab._learning(grown, base).oi) == len(lab._learning(grown, base).bars)  # noqa: SLF001


H4 = [{"a": "close", "op": ">", "b": "h4_ema50"}, {"a": "h4_rsi14", "op": ">", "b": "const", "x": 50}]


def test_an_hourly_rule_may_read_the_four_hour_candle_a_four_hour_rule_not() -> None:
    rule = lab.parse_rules(answer({**GOOD, "conditions": H4}))[0]
    assert rule.tf == "1h" and rule.uses_higher
    assert not lab.parse_rules(answer(GOOD))[0].uses_higher
    assert lab.parse_rules(answer({**GOOD, "tf": "4h", "conditions": H4})) == []  # would read itself
    assert "h4_ema50" in lab.prompt(pb.PlaybookConfig(), TRADING, [])
    assert "rr ≥ 1.7" in lab.prompt(pb.PlaybookConfig(), TRADING, [])
    assert "4h" in lab._by_timeframe({"X": prepared()}, [rule])  # noqa: SLF001 — its candles get built


def test_the_hourly_rule_sees_only_the_four_hour_candle_that_has_closed() -> None:
    n = 4 * (pb.WARMUP + 60)
    start = NOW - timedelta(hours=n)
    daily = rising(260, start - timedelta(days=260), timedelta(days=1), 1.0)
    hourly = rising(n, start, timedelta(hours=1))
    prep = pb.prepare(hourly, daily)
    rule = lab.parse_rules(answer({**GOOD, "conditions": H4}))[0]
    i = next(j for j in range(n - 10, n) if hourly[j].t.hour % 4 == 0)  # the first hour of a 4h bucket
    found = lab.Detector(rule)._higher_at(prep, i, "BTC/USDT")  # noqa: SLF001
    assert found is not None
    four, k = found
    assert four.bars[k].t + timedelta(hours=4) == hourly[i].t  # the bucket before — its own is still open
    assert lab.Detector(rule)._higher_at(prep, i - 1, "BTC/USDT")[1] == k  # noqa: SLF001 — it just closed
    signal = lab.Detector(rule)(prep, i, "BTC/USDT")
    assert len(signal) == 1
    # a crash in the hours after i (its own bucket included) changes nothing at i: no look ahead
    crash = hourly[: i + 1] + [pb.Bar(b.t, 1.0, 1.0, 1.0, 1.0, 10.0) for b in hourly[i + 1 :]]
    assert lab.Detector(rule)(pb.prepare(crash, daily), i, "BTC/USDT") == signal
    assert lab.Detector(rule, {"BTC/USDT": four})(prep, i, "BTC/USDT") == signal  # the lab's own 4h candles


def test_an_unwarmed_four_hour_candle_keeps_the_rule_silent() -> None:
    prep = prepared()  # WARMUP + 60 hours: far too few 4h candles for a warmed-up ema200
    rule = lab.parse_rules(answer({**GOOD, "conditions": H4}))[0]
    assert lab.Detector(rule)(prep, len(prep.bars) - 1, "BTC/USDT") == []


def test_the_scan_gives_an_hourly_rule_on_the_four_hour_candle_enough_hours(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hourly = rising(4 * (pb.WARMUP + 50), NOW - timedelta(hours=4 * (pb.WARMUP + 50)), timedelta(hours=1))
    daily = rising(260, NOW - timedelta(days=260), timedelta(days=1), 1.0)
    asked: list[datetime] = []

    def fetch_bars(symbol: str, tf: str, a: datetime, b: datetime, **k: Any) -> list[pb.Bar]:
        if tf == "1h":
            asked.append(a)
            return [bar for bar in hourly if bar.t >= a]
        return daily

    monkeypatch.setattr(pb, "fetch_bars", fetch_bars)
    rule = lab.parse_rules(answer({**GOOD, "conditions": H4}))[0]
    signals = pb.scan(
        "BTC/USDT", pb.PlaybookConfig(), set(), extra=lab.Detector(rule), coarse=True, clock=lambda: NOW
    )
    assert [s.setup for s in signals] == [rule.setup]
    assert pb.scan("BTC/USDT", pb.PlaybookConfig(), set(), extra=lab.Detector(rule), clock=lambda: NOW) == []
    assert asked[1] > asked[0]  # without coarse only WARMUP + 50 hours: the 4h candle is not warmed up


def test_an_older_four_hour_rule_does_not_break_a_round_of_hourly_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dedupe re-simulates every older rule: a 4h one needs its candles even when this round has none."""
    simulated(monkeypatch, *WINNER)
    desk, _ = make(tmp_path, monkeypatch, answer({**GOOD, "tf": "4h"}), answer({**GOOD, "rr": 3}))
    desk.run(lambda: True)
    desk._clock = lambda: NOW + timedelta(days=2)
    assert "keine besteht" in desk.run(lambda: True)[0]  # trades like the earlier one: no look, no crash


def test_lab_and_scanner_read_the_same_four_hour_values_from_different_starts() -> None:
    """Codex 22.11.: the lab's 4h candles start ~5 months earlier than the scanner's rolling window — after
    the warmup the EMA seed is gone (the same tolerance every 1h/4h rule already lives with)."""
    long_n = 4 * (pb.WARMUP + 50) + lab.EXTRA_WARMUP
    start = NOW - timedelta(hours=long_n)
    daily = rising(400, start - timedelta(days=260), timedelta(days=1), 1.0)
    hourly = [
        pb.Bar(b.t, b.o, b.h * (1 + 0.02 * math.sin(i / 7)), b.l, b.c * (1 + 0.01 * math.sin(i / 5)), b.v)
        for i, b in enumerate(rising(long_n, start, timedelta(hours=1)))
    ]  # fmt: skip
    lab_prep = pb.prepare(hourly, daily)
    scan_prep = pb.prepare(hourly[-4 * (pb.WARMUP + 50) :], daily)
    rule = lab.parse_rules(answer({**GOOD, "conditions": H4}))[0]
    a = lab.Detector(rule)._higher_at(lab_prep, len(lab_prep.bars) - 1, "X")  # noqa: SLF001
    b = lab.Detector(rule)._higher_at(scan_prep, len(scan_prep.bars) - 1, "X")  # noqa: SLF001
    assert a is not None and b is not None and a[0].bars[a[1]].t == b[0].bars[b[1]].t
    for series in ("ema20", "ema50", "ema200", "atr14"):
        x, y = getattr(a[0], series)[a[1]], getattr(b[0], series)[b[1]]
        assert abs(x - y) / x < 1e-4, series


Q = timedelta(minutes=15)


def quarters(n: int, end: datetime = NOW) -> pb.Prepared:
    start = end - Q * n
    daily = rising(260, start - timedelta(days=260), timedelta(days=1), 1.0)
    return pb.prepare(rising(n, start, Q, 0.02), daily, 200, Q)


def test_thirty_minute_candles_come_from_complete_aligned_quarter_pairs() -> None:
    prep = quarters(8, NOW + Q)  # 08:15 … 10:00 opens: the first quarter (08:15) has no partner
    two = pb.coarser(prep, 2)
    assert prep.step == Q and two.step == timedelta(minutes=30)
    assert [b.t.minute for b in two.bars] == [30, 0, 30]  # 08:30, 09:00, 09:30 — 10:00 is still alone
    assert two.bars[0].h == max(b.h for b in prep.bars[1:3]) and two.bars[0].c == prep.bars[2].c
    assert pb.coarser(pb.prepare(rising(8, NOW, timedelta(hours=1)), rising(260, NOW - timedelta(days=260),
                                 timedelta(days=1), 1.0)), 4).step == timedelta(hours=4)  # fmt: skip


def test_a_fifteen_minute_rule_names_its_own_candle_and_fires_only_there() -> None:
    rule = lab.parse_rules(answer({**GOOD, "tf": "15m", "conditions": [
        {"a": "close", "op": ">", "b": "ema20"}, {"a": "high", "op": ">", "b": "high_24"},
    ]}))[0]  # fmt: skip
    hourly = lab.parse_rules(answer({**GOOD, "conditions": [
        {"a": "close", "op": ">", "b": "ema20"}, {"a": "high", "op": ">", "b": "high_24"}]}))[0]  # fmt: skip
    assert rule.fine and rule.tf == "15m" and rule.id != hourly.id
    prep = quarters(pb.WARMUP + 60)
    i = len(prep.bars) - 1
    [signal] = lab.Detector(rule)(prep, i, "BTC/USDT")
    assert signal.bar_open == prep.bars[i].t and pb.signal_close(signal, Q) == NOW  # its own close
    assert lab.Detector(rule)(pb.coarser(prep, 2), len(prep.bars) // 2 - 1, "BTC/USDT") == []
    assert lab.parse_rules(answer({**GOOD, "tf": "15m", "conditions": H4}))[0].uses_higher


def test_short_rules_get_fifteen_minute_history_with_their_own_warmup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fine = {"X": quarters(pb.WARMUP + 60 + lab.FINE_EXTRA)}
    short = lab.parse_rules(answer({**GOOD, "tf": "30m"}))[0]
    split = lab._by_timeframe({}, [short], fine)  # noqa: SLF001
    assert len(split["15m"]["X"].bars) == pb.WARMUP + 60
    assert split["30m"]["X"].step == timedelta(minutes=30)
    with pytest.raises(TradingError, match="15-Minuten"):
        lab._by_timeframe({}, [short])  # noqa: SLF001
    asked: list[str] = []

    def history(*a: Any, interval: str = "1h", **k: Any) -> tuple[Any, Any, datetime]:
        asked.append(interval)
        return {}, {}, CUT

    simulated(monkeypatch, *WINNER)
    desk, _ = make(tmp_path, monkeypatch, answer({**GOOD, "tf": "15m"}))
    monkeypatch.setattr(lab, "load_history", history)
    desk.run(lambda: True)
    assert asked == ["1h", "15m"]  # the short candles only once a short rule is in play


def test_the_quarter_scan_sees_only_the_newest_finished_quarter(monkeypatch: pytest.MonkeyPatch) -> None:
    now = NOW + timedelta(minutes=31)  # 10:31: the 10:15 quarter and the 10:00 half hour have just closed
    quarter = now.replace(minute=30)
    bars = rising(2 * (pb.WARMUP + 50) + 2, quarter - Q * (2 * (pb.WARMUP + 50) + 2), Q, 0.02)
    daily = rising(260, NOW - timedelta(days=260), timedelta(days=1), 1.0)
    hourly = rising(4 * (pb.WARMUP + 50), NOW - timedelta(hours=4 * (pb.WARMUP + 50)), timedelta(hours=1))
    feeds = {"15m": bars, "1d": daily, "1h": hourly}
    monkeypatch.setattr(pb, "fetch_bars", lambda s, tf, a, b, **k: [x for x in feeds[tf] if a <= x.t < b])
    seen: list[tuple[timedelta, datetime]] = []

    def extra(prep: pb.Prepared, i: int, symbol: str) -> list[pb.Signal]:
        seen.append((prep.step, prep.bars[i].t))
        return []

    higher: dict[str, pb.Prepared] = {}
    pb.scan_fine("BTC/USDT", pb.PlaybookConfig(), extra, thirty=True, higher=higher, clock=lambda: now)
    assert seen == [(Q, quarter - Q), (timedelta(minutes=30), quarter - 2 * Q)]
    assert higher["BTC/USDT"].step == timedelta(hours=4)
    feeds["15m"] = bars[:-1]  # the newest quarter is missing: no signal from an older one
    seen.clear()
    assert pb.scan_fine("BTC/USDT", pb.PlaybookConfig(), extra, clock=lambda: now) == [] and seen == []


def test_codex_37_15_arena_lessons_never_reach_the_rule_search() -> None:
    """Decision 26.11. (Codex 14): the arena's losses lie in the lab's test period — as ideas they would leak
    test outcomes into the rule search. The input path is gone (Codex 37.15), not just unwired."""
    import inspect

    from ace_core import setup_lab
    from ace_core.playbook import PlaybookConfig

    assert "ideas" not in inspect.signature(setup_lab.prompt).parameters
    assert "ideas" not in inspect.signature(setup_lab.SetupLab).parameters
    assert "Arena" not in setup_lab.prompt(PlaybookConfig(), TRADING, [])
