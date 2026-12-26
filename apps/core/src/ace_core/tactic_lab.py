"""Taktik-Backtest.

Only tactics with a PROVEN edge may run as fixed rules on the server. The arena's tactics are free text in
the Brain; a server rule must be code. So this is a small FIXED catalogue of mechanical versions of them,
long AND short, on finished 1-hour candles, judged with the playbook's own machinery (``playbook.stats`` /
``judge``, the same fees and slippage):

* ``pd_break``  Vortages-Hoch/-Tief-Bruch: first close beyond yesterday's high (low) on >= 1.5x volume.
* ``pd_sweep``  Liquiditaets-Sweep: yesterday's low (high) is taken out and won back in one candle, long wick.
* ``momentum``  Momentum-Fortsetzung: close above (below) EMA20 > EMA50, a 12-hour extreme, >= 2x volume.
* ``pullback``  Trend-Pullback: EMA20 > 50 > 200 (or the reverse), the candle touches the 20-EMA, closes back.
* ``retest``    Bruch + Ruecktest (25.12.): yesterday's level was broken at most 12 candles ago on the same
                day; this candle touches it again and closes on the broken side.

Everything that decides a result is fixed BEFORE looking at it (no tuning to the numbers): stop 1.5 ATR,
target 2 R, time stop after ``HOURS_HELD`` hours (= ``max_hold_hours`` 8 of ``trading.yaml``), one
position per market and tactic, no regime filter (the arena fires on everything). Four variants per
tactic and side: 1h or 4h candles, entry as a market order at the next open or as a one-candle limit
at the signal close (maker fee).
Every tactic, side and variant is one look (``LOOKS``): a tactic counts as proven only if the test part
(the newer 30 %) passes the playbook's
``judge`` with Noah's bar (>= 100 test trades, PF >= 1.2), its t-value on daily totals clears the Bonferroni
bound for all looks, it did not lose in the learning part AND it beats the random-entry control of its own
variant (same exits and costs) by the minimum expectancy: a tactic that does not beat luck has no edge.

Honest limits: no funding/open-interest/news (not replayable), shorts pay no funding here (spot-style
paper), market entries cost more than the arena's limit entries, and passing says a rule looked good in the
past, nothing certain about the future. Paper only; nothing here can reach an order.
"""

from __future__ import annotations

import json
import random
import statistics
import sys
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import NormalDist
from typing import Any

from ace_kernel.clock import to_wire

from .playbook import (
    WARMUP,
    Bar,
    Costs,
    PlaybookConfig,
    Prepared,
    SimTrade,
    coarser,
    costs,
    in_sample,
    judge,
    out_of_sample,
    pf_text,
    prepare,
    stats,
)
from .trading import TradingConfig

TACTICS = ("pd_break", "pd_sweep", "momentum", "pullback", "retest")
TACTIC_DE = {
    "pd_break": "Vortages-Hoch/Tief-Bruch",
    "pd_sweep": "Liquiditäts-Sweep",
    "momentum": "Momentum-Fortsetzung",
    "pullback": "Trend-Pullback",
    "retest": "Bruch + Rücktest",
}
SIDES = ("long", "short")
STOP_ATR = 1.5
RR = 2.0
HOURS_HELD = 8  # max_hold_hours of trading.yaml: the time stop, in hours (2 candles on 4h)
VARIANTS = (
    ("1h", "markt", ""),
    ("1h", "limit", ""),
    ("4h", "markt", ""),
    ("4h", "limit", ""),
    ("1h", "limit", "fund"),
    ("4h", "limit", "fund"),
    ("15m", "markt", ""),
    ("15m", "limit", ""),
)
FUND_BP = 1.0  # Binance's neutral funding: 0.01 % per 8 h
MAJORS_15M = ("BTC/USDT", "ETH/USDT", "SOL/USDT", "BNB/USDT", "XRP/USDT", "DOGE/USDT")
WINDOW_DAYS = 730
OOS_SHARE = 0.3
MIN_TRADES_OOS = 100
SESSIONS = {"asien": (0, 8), "europa": (8, 16), "usa": (16, 24)}
SESSION_VARIANTS = ("1h-limit", "4h-limit")
LOOKS = len(TACTICS) * len(SIDES) * (len(VARIANTS) + len(SESSIONS) * len(SESSION_VARIANTS))
BONFERRONI_T = NormalDist().inv_cdf(1 - 0.05 / LOOKS)  # one-sided, alpha 0.05 shared by every look


def _prev_day_levels(bars: Sequence[Bar]) -> list[tuple[float, float] | None]:
    """(high, low) of the previous COMPLETE UTC day for every candle; None while it is unknown."""
    high: dict[Any, float] = {}
    low: dict[Any, float] = {}
    for b in bars:
        day = b.t.date()
        high[day] = max(high.get(day, b.h), b.h)
        low[day] = min(low.get(day, b.l), b.l)
    out: list[tuple[float, float] | None] = []
    for b in bars:
        before = b.t.date() - timedelta(days=1)
        out.append((high[before], low[before]) if before in high else None)
    return out


def detect(prep: Prepared, i: int, day: Sequence[tuple[float, float] | None]) -> list[tuple[str, str]]:
    """(tactic, side) signals on the FINISHED candle ``i`` — only data up to and including ``i`` is used."""
    level = day[i] if i >= WARMUP else None
    e20, e50, e200, a, v20 = prep.ema20[i], prep.ema50[i], prep.ema200[i], prep.atr14[i], prep.vol20[i - 1]
    if level is None or e20 is None or e50 is None or e200 is None or not a or not v20:
        return []
    pdh, pdl = level
    bar, last = prep.bars[i], prep.bars[i - 1]
    span = bar.h - bar.l
    found: list[tuple[str, str]] = []
    if bar.v >= 1.5 * v20:
        if bar.c > pdh >= last.c:
            found.append(("pd_break", "long"))
        if bar.c < pdl <= last.c:
            found.append(("pd_break", "short"))
    if span > 0:
        if bar.l < pdl < bar.c and min(bar.o, bar.c) - bar.l >= 0.5 * span:
            found.append(("pd_sweep", "long"))
        if bar.h > pdh > bar.c and bar.h - max(bar.o, bar.c) >= 0.5 * span:
            found.append(("pd_sweep", "short"))
    closes12 = [b.c for b in prep.bars[i - 11 : i + 1]]
    if bar.v >= 2 * v20:
        if bar.c > e20 > e50 and bar.c >= max(closes12):
            found.append(("momentum", "long"))
        if bar.c < e20 < e50 and bar.c <= min(closes12):
            found.append(("momentum", "short"))
    if e20 > e50 > e200 and bar.l <= e20 * 1.001 and bar.c > e20 and bar.c > bar.o:
        found.append(("pullback", "long"))
    if e20 < e50 < e200 and bar.h >= e20 * 0.999 and bar.c < e20 and bar.c < bar.o:
        found.append(("pullback", "short"))
    # Bruch + Rücktest: a candle of the SAME day closed beyond yesterday's level (12 candles back at most),
    # this one comes back to it and closes on the broken side again
    since = [k for k in range(max(i - 12, 1), i) if prep.bars[k].t.date() == bar.t.date()]
    if bar.l <= pdh * 1.001 and bar.c > max(pdh, bar.o):
        if any(prep.bars[k].c > pdh >= prep.bars[k - 1].c for k in since):
            found.append(("retest", "long"))
    if bar.h >= pdl * 0.999 and bar.c < min(pdl, bar.o):
        if any(prep.bars[k].c < pdl <= prep.bars[k - 1].c for k in since):
            found.append(("retest", "short"))
    return found


def _trade(
    bars: Sequence[Bar],
    i: int,
    symbol: str,
    tactic: str,
    side: str,
    atr: float,
    c: Costs,
    step: timedelta,
    limit: bool = False,
) -> tuple[SimTrade | None, int]:
    """Enter at candle i+1 (market at its open, or a one-candle limit at the signal close), stop first,
    target as a resting limit, time stop at the close of the last candle of ``HOURS_HELD``.
    (trade or None, index of the last candle the position held)."""
    hold = int(timedelta(hours=HOURS_HELD) / step)
    j = i + 1
    if j + hold > len(bars):
        return None, j
    sign = 1 if side == "long" else -1
    ref = bars[i].c
    stop, target = ref - sign * STOP_ATR * atr, ref + sign * RR * STOP_ATR * atr
    first = bars[j]
    entry, fee_in, resting = first.o * (1 + sign * c.slip), c.taker, False
    if (
        limit
    ):  # like ``playbook.fill_entry``: opening through the limit is a market fill, touching it a maker fill
        if (ref - first.o) * sign <= 0:
            if (ref - (first.l if sign > 0 else first.h)) * sign <= 0:
                return None, j  # never filled: no trade
            entry, fee_in, resting = ref, c.maker, True
    if (entry - stop) * sign <= 0 or (target - entry) * sign <= 0:
        return None, j  # the open already gapped past the stop or the target: no trade
    stop_fill = stop * (1 - sign * c.slip)
    risk = (entry - stop_fill) * sign + fee_in * entry + c.taker * stop_fill
    exit_price, fee, reason, last = 0.0, c.taker, "Zeit", j + hold - 1
    for k in range(j, j + hold):
        b = bars[k]
        if (b.l <= stop) if sign > 0 else (b.h >= stop):
            worst = min(stop, b.o) if sign > 0 else max(stop, b.o)  # a gap through the stop fills at the open
            exit_price, fee, reason, last = worst * (1 - sign * c.slip), c.taker, "Stop", k
            break
        if not (resting and k == j) and ((b.h > target) if sign > 0 else (b.l < target)):
            exit_price, fee, reason, last = target, c.maker, "Ziel", k
            break
    else:
        exit_price = bars[last].c * (1 - sign * c.slip)
    r = ((exit_price - entry) * sign - fee_in * entry - fee * exit_price) / risk
    return SimTrade(f"{tactic}:{side}", symbol, bars[j].t, bars[last].t + step, r, reason), last


def fund_ok(side: str, funding: float | None) -> bool:
    """The overlay: never without a known funding rate (fails closed), against the crowd otherwise."""
    return funding is not None and (funding <= FUND_BP if side == "long" else funding >= FUND_BP)


def _until(prep: Prepared, end: datetime) -> list[Bar]:
    """The candles that were finished at ``end`` — later ones never count."""
    return [b for b in prep.bars if b.t + prep.step <= end]


def simulate(
    preps: dict[str, Prepared],
    c: Costs,
    start: datetime,
    end: datetime,
    limit: bool = False,
    fund: bool = False,
) -> list[SimTrade]:
    """Every tactic and side on its own (one position per market at a time), from ``start`` to ``end``."""
    trades: list[SimTrade] = []
    for symbol, prep in preps.items():
        bars = _until(prep, end)
        day = _prev_day_levels(bars)
        free = {(t, s): 0 for t in TACTICS for s in SIDES}
        for i in range(WARMUP, len(bars) - 1):
            if bars[i].t < start:
                continue
            a = prep.atr14[i]
            for tactic, side in detect(prep, i, day):
                if i + 1 < free[tactic, side] or not a:
                    continue
                if fund and not fund_ok(side, prep.funding[i] if prep.funding else None):
                    continue
                trade, last = _trade(bars, i, symbol, tactic, side, a, c, prep.step, limit)
                free[tactic, side] = last + 1
                if trade is not None:
                    trades.append(trade)
    return sorted(trades, key=lambda t: t.entry_at)


def _t(trades: Sequence[SimTrade]) -> float | None:
    """t-value of the DAILY total R (trades entered on one day move together, so they count as one sample).
    Residual limit: days are still treated as independent."""
    daily: defaultdict[Any, float] = defaultdict(float)
    for t in trades:
        daily[t.entry_at.date()] += t.r
    if len(daily) < 2:
        return None
    sd = statistics.stdev(daily.values())
    return statistics.fmean(daily.values()) / (sd / len(daily) ** 0.5) if sd > 0 else None


@dataclass(frozen=True)
class Rhythm:
    """How many trades the rules would have opened per UTC day (one account, no cap of any gate)."""

    per_day_mean: float
    per_day_max: int
    peak_open: int


def rhythm(trades: Sequence[SimTrade], days: int) -> Rhythm:
    if not trades:
        return Rhythm(0.0, 0, 0)
    per_day = Counter(t.entry_at.date() for t in trades)
    events = sorted(
        [(t.entry_at, 1) for t in trades] + [(t.exit_at, -1) for t in trades], key=lambda e: (e[0], e[1])
    )
    now = peak = 0
    for _, delta in events:
        now += delta
        peak = max(peak, now)
    return Rhythm(len(trades) / days, max(per_day.values()), peak)


def control_trades(
    preps: dict[str, Prepared],
    c: Costs,
    start: datetime,
    end: datetime,
    limit: bool = False,
    fund: bool = False,
) -> list[SimTrade]:
    """Random side on a random 1 % of candles, SAME exits and costs: what luck minus fees earns."""
    rng = random.Random(7)
    trades: list[SimTrade] = []
    for symbol, prep in preps.items():
        bars, free = _until(prep, end), 0
        for i in range(WARMUP, len(bars) - 1):
            a = prep.atr14[i]
            if bars[i].t < start or i + 1 < free or not a or rng.random() > 0.01:
                continue
            side = rng.choice(SIDES)
            if fund and not fund_ok(side, prep.funding[i] if prep.funding else None):
                continue
            trade, last = _trade(bars, i, symbol, "zufall", side, a, c, prep.step, limit)
            free = last + 1
            if trade is not None:
                trades.append(trade)
    return trades


def control(
    preps: dict[str, Prepared],
    c: Costs,
    start: datetime,
    end: datetime,
    cut: datetime,
    limit: bool = False,
    fund: bool = False,
) -> dict[str, Any]:
    """Stats of the random control's test part. A tactic that does not beat this has no edge, whatever its
    own numbers look like."""
    return stats(out_of_sample(control_trades(preps, c, start, end, limit, fund), cut))


def in_session(trades: Sequence[SimTrade], session: tuple[int, int]) -> list[SimTrade]:
    """Trades entered in the UTC hours [from, to) — 20.12. time-of-day look (Asia / Europe / US)."""
    return [t for t in trades if session[0] <= t.entry_at.hour < session[1]]


def judge_tactic(
    is_stats: dict[str, Any],
    oos_stats: dict[str, Any],
    oos_t: float | None,
    cfg: PlaybookConfig,
    luck_r: float | None,
) -> list[str]:
    """Every reason a tactic may NOT run as a rule (empty = proven): the playbook's gate, the t-bound, and
    beating the random control (``luck_r``, its average R) by at least the playbook's minimum expectancy.
    A control without trades fails closed."""
    why = judge(is_stats, oos_stats, cfg)
    exp = oos_stats.get("expectancy_r")
    if luck_r is None or exp is None or exp < luck_r + cfg.min_expectancy_r:
        why.append("nicht besser als der Zufall (Kontrolle mit gleichen Kosten)")
    shown = "unklar" if oos_t is None else f"{oos_t:.2f}"
    if oos_t is None or oos_t < BONFERRONI_T:
        why.append(f"t-Wert im Test {shown} < {BONFERRONI_T} ({LOOKS} Blicke)")
    return why


def run(
    preps: dict[str, Prepared],
    trading: TradingConfig,
    *,
    end: datetime,
    now: datetime | None = None,
    fast: dict[str, Prepared] | None = None,
) -> dict[str, Any]:
    """The report: per variant, tactic and side the learning part, the test part and the verdict, plus the
    rhythm and the random control of the SAME variant."""
    cfg = PlaybookConfig(rr=RR, min_trades_oos=MIN_TRADES_OOS, backtest_days=WINDOW_DAYS, oos_share=OOS_SHARE)
    start = end - timedelta(days=WINDOW_DAYS)
    cut = start + (end - start) * (1 - OOS_SHARE)
    price = costs(cfg, trading)
    tactics: dict[str, Any] = {}
    rhythms: dict[str, Any] = {}
    controls: dict[str, Any] = {}
    for frame, entry, overlay in VARIANTS:
        variant = f"{frame}-{entry}" + (f"+{overlay}" if overlay else "")
        if frame == "15m":
            if not fast:  # the 15-minute candles come from the network: without them the variant is skipped
                continue
            use = fast
        else:
            use = preps if frame == "1h" else {k: coarser(p, 4) for k, p in preps.items()}
        limit, fund = entry == "limit", overlay == "fund"
        mine = simulate(use, price, start, end, limit, fund)
        luck_trades = control_trades(use, price, start, end, limit, fund)
        luck = controls[variant] = stats(out_of_sample(luck_trades, cut))
        rhythms[variant] = rhythm(mine, WINDOW_DAYS).__dict__
        for tactic in TACTICS:
            for side in SIDES:
                part = [t for t in mine if t.setup == f"{tactic}:{side}"]
                learn, test = in_sample(part, cut), out_of_sample(part, cut)
                is_s, oos_s = stats(learn), stats(test)
                why = judge_tactic(is_s, oos_s, _t(test), cfg, luck["expectancy_r"])
                tactics[f"{variant}|{tactic}:{side}"] = {
                    "name": f"{TACTIC_DE[tactic]} ({'Long' if side == 'long' else 'Short'}, {variant})",
                    "variant": variant,
                    "in_sample": is_s,
                    "out_of_sample": oos_s,
                    "oos_t": _t(test),
                    "rhythm": rhythm(part, WINDOW_DAYS).__dict__,
                    "proven": not why,
                    "why_not": why,
                }
                if variant not in SESSION_VARIANTS:
                    continue
                for name, hours in SESSIONS.items():  # the same rules, only entered in one session
                    s_part = in_session(part, hours)
                    s_learn, s_test = in_sample(s_part, cut), out_of_sample(s_part, cut)
                    s_luck = stats(out_of_sample(in_session(luck_trades, hours), cut))
                    s_oos = stats(s_test)
                    s_why = judge_tactic(stats(s_learn), s_oos, _t(s_test), cfg, s_luck["expectancy_r"])
                    tactics[f"{variant}|{tactic}:{side}|{name}"] = {
                        "name": f"{TACTIC_DE[tactic]} ({side.capitalize()}, {variant}, {name})",
                        "variant": variant,
                        "session": name,
                        "control": s_luck,
                        "in_sample": stats(s_learn),
                        "out_of_sample": s_oos,
                        "oos_t": _t(s_test),
                        "proven": not s_why,
                        "why_not": s_why,
                    }
    return {
        "schema": 2,
        "generated_at": to_wire(now or datetime.now(UTC)),
        "window": [to_wire(start), to_wire(end)],
        "split_at": to_wire(cut),
        "markets": len(preps),
        "looks": LOOKS,
        "t_bound": BONFERRONI_T,
        "params": {
            "stop_atr": STOP_ATR,
            "rr": RR,
            "hours_held": HOURS_HELD,
            "min_trades_oos": MIN_TRADES_OOS,
        },
        "rhythm_all": rhythms,
        "control_random": controls,
        "tactics": tactics,
        "method": "Binance-Kerzen (1h und daraus 4h), feste Regeln vor dem Blick, Einstieg Markt oder "
        "Limit zum Signal-Schluss (eine Kerze), Gebühren + Schlupf, Stop vor Ziel, Zeit-Stopp 8 h; "
        "70 % Lernen / 30 % Test; kein Funding/News.",
    }


def history(cache: Path, trading: TradingConfig) -> tuple[dict[str, Prepared], datetime]:
    """Prepared 1-hour candles of every allowlisted market from the candle cache (no network), and the
    end of the newest candle all markets share. The regime is unused here, so daily candles are not needed."""
    from .playbook import STEP, _read_cache  # noqa: PLC0415 — the cache format is the playbook's
    from .trading import SYMBOLS  # noqa: PLC0415

    raw: dict[str, list[Bar]] = {}
    for symbol in trading.allowlist:
        bars = _read_cache(cache / f"klines-{SYMBOLS[symbol]}-1h.json", STEP["1h"])
        if len(bars) < WARMUP + 24 * 100:
            raise ValueError(f"{symbol}: zu wenig Kerzen im Cache")
        raw[symbol] = bars
    last = min(b[-1].t for b in raw.values())
    preps = {s: prepare([b for b in bars if b.t <= last], [], 200) for s, bars in raw.items()}
    return preps, last + timedelta(hours=1)


def with_funding_from_binance(preps: dict[str, Prepared], end: datetime) -> dict[str, Prepared]:
    """Funding rates (public Binance perpetuals) onto every market; a market without a readable history keeps
    none, so the funding overlay never trades it."""
    from .playbook import fetch_funding, with_funding  # noqa: PLC0415
    from .trading import TradingError  # noqa: PLC0415

    out: dict[str, Prepared] = {}
    for symbol, prep in preps.items():
        try:
            out[symbol] = with_funding(prep, fetch_funding(symbol, prep.bars[0].t - timedelta(days=1), end))
        except TradingError as exc:
            print(f"{symbol}: kein Funding ({exc})", file=sys.stderr)
            out[symbol] = prep
    return out


def history_15m(cache: Path, end: datetime, symbols: Sequence[str] = MAJORS_15M) -> dict[str, Prepared]:
    """15-minute candles of a few majors (Binance, kept in the candle cache; the first run takes minutes)."""
    from .playbook import STEP, cached_bars  # noqa: PLC0415

    start = end - timedelta(days=WINDOW_DAYS + 12)  # the warm-up of 1000 candles is about ten days
    return {s: prepare(cached_bars(s, "15m", start, end, cache), [], 200, STEP["15m"]) for s in symbols}


def summary(report: dict[str, Any]) -> str:
    rows = [f"{report['looks']} Blicke, t-Grenze {report['t_bound']:.2f}"]
    for variant, ctl in report["control_random"].items():
        rows.append(
            f"== {variant}: Zufall {ctl['trades']} Trades, PF {pf_text(ctl)}, "
            f"Ø {(ctl['expectancy_r'] or 0):+.2f} R; "
            f"alle Regeln Ø {report['rhythm_all'][variant]['per_day_mean']:.1f} Trades/Tag"
        )
        for row in (r for r in report["tactics"].values() if r["variant"] == variant):
            oos, learn = row["out_of_sample"], row["in_sample"]
            t_shown = "?" if row["oos_t"] is None else f"{row['oos_t']:.1f}"
            rows.append(
                f"{row['name']}: {oos['trades']} Trades, PF {pf_text(oos)}, "
                f"Ø {(oos['expectancy_r'] or 0):+.2f} R (Lern-PF {pf_text(learn)}, t {t_shown})"
                + (" → BELEGT" if row["proven"] else "")
            )
    proven = [r["name"] for r in report["tactics"].values() if r["proven"]]
    rows.append("BELEGT: " + (", ".join(proven) if proven else "keine"))
    return "\n".join(rows)


def main() -> None:  # python -m ace_core.tactic_lab  (run from the repo root)
    from .trading import load_trading_config  # noqa: PLC0415

    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    root = Path.cwd()
    trading = load_trading_config(root / "config" / "trading.yaml")
    cache = root / "data" / "cache" / "candles"
    preps, end = history(cache, trading)
    preps = with_funding_from_binance(preps, end)
    fast = None if "--no15" in sys.argv else history_15m(cache, end)
    report = run(preps, trading, end=end, fast=fast)
    (root / "data" / "tactic_report.json").write_text(
        json.dumps(report, indent=1, ensure_ascii=False), "utf-8"
    )
    print(summary(report))


if __name__ == "__main__":
    main()
