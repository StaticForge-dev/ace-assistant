"""Ace's playbook.

The process the Brain describes for every professional (Backtesting-Methodik, Markt-Wizards, Bellafiore):
**define a setup exactly → test it on history with fees, slippage and an out-of-sample part → only then
forward-test it on paper → keep a journal per setup.** Nothing here is a signal source by itself:

* **Three setups** from Noah's Brain page „Trading-Setups (Anfänger)“, written down mechanically (no
  interpretation), long only (spot), on finished 1-hour candles:
  ``trend_pullback`` (Setup 3: pullback into the rising 20-EMA inside an uptrend, rejection close),
  ``sweep_reclaim`` (Setup 1 + the SMC filter from „Trader-Ansätze“: the low of the last two days is swept
  and reclaimed in the same candle, long lower wick), ``volume_breakout`` (Setup 2 + the VCP idea: a tight
  one-day range broken on ≥ 2× volume, close near the high).
* **Defence first** (Paul Tudor Jones in the Brain): every setup only while the last daily close is above
  its 200-day average. Stop and target are fixed before the entry; the target is ``rr`` × the risk.
* **Backtest** (``backtest``): two years of Binance candles, entry at the next candle's open plus slippage,
  fees on both sides (the same R formula as the paper risk gate), a stop and a target in the same candle =
  the stop (worst case), Noah's session window, max trades per day, the daily loss stop. The older 70 % is
  the in-sample part, the newer 30 % the out-of-sample test. A setup becomes **active** only if it passes
  the out-of-sample gate (enough trades, profit factor, expectancy) AND did not lose in-sample.
* **Scanner** (``scan``): on the newest finished candle, only active setups, only a fresh report (older
  than ``report_max_age_days`` → nothing is active). What it finds goes through the normal paper risk gate
  (``PaperDesk.open``) — the gate, not the scanner, decides about size, news rule, limits.

Limits that are honest rather than hidden: the news rule cannot be replayed historically (no consensus
archive before Ace started), funding/open interest are not part of these three setups (the setup lab may
read funding since 2026-11-21, open interest has no long history), and past results say nothing
certain about the future.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from time import sleep as _sleep
from typing import Any

import yaml
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire

from .official import Download, SourceError, download
from .trading import (
    BERLIN,
    BINANCE_KLINES,
    DAILY_LOSS_FACTOR,
    MAX_CANDLES,
    MIN_SIZE_SHARE,
    SYMBOLS,
    TICKS,
    TradingConfig,
    TradingError,
    risk_tier,
)

SETUPS = ("trend_pullback", "sweep_reclaim", "volume_breakout")
SETUP_DE = {
    "trend_pullback": "Trend-Pullback",
    "sweep_reclaim": "Sweep & Reclaim",
    "volume_breakout": "Volumen-Breakout",
}
STEP = {
    "15m": timedelta(minutes=15), "30m": timedelta(minutes=30), "1h": timedelta(hours=1),
    "4h": timedelta(hours=4), "1d": timedelta(days=1),
}  # fmt: skip
#: 1-hour candles before the first signal. 1000 (not 200): the EMA 200 forgets its seed only after many
#: updates — scanner and backtest must compute the same values (Codex), (1 − 2/201)^1000 ≈ 0.005 %.
WARMUP = 1000
STRATEGY_VERSION = (
    # bump on any change to detect()/simulate(): old results stop counting (5: limit fills, 6: no dust,
    # 7: position cap + R against the risk actually taken, like the paper gate)
    7
)
MAX_FETCH_PAGES = 100
PAGE_RETRIES = (1.0, 3.0)
#: positioning features of the setup lab only (public, no key): settled perpetual funding (Binance USDⓈ-M)
#: and open interest (Bybit, whose history goes back years — Binance keeps 30 days)
BINANCE_FUNDING = "https://fapi.binance.com/fapi/v1/fundingRate?symbol={symbol}&startTime={start}&limit=1000"
FUNDING_PAGE = 1000
#: 4-hour snapshots: ~27 pages per market for the lab window instead of ~110 hourly ones
BYBIT_OI = (
    "https://api.bybit.com/v5/market/open-interest?category=linear&symbol={symbol}&intervalTime=4h"
    "&startTime={start}&endTime={end}&limit=200{cursor}"
)
OI_PAGES = 60
_CURSOR = re.compile(r"[A-Za-z0-9%=_.\-]{1,200}")  # Bybit's own cursor, already URL-encoded
#: nothing for a day (a symbol without futures then, an API hole) → unknown, never an old value
POSITION_STALE = timedelta(hours=24)


# --- config ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PlaybookConfig:
    enabled: tuple[str, ...] = SETUPS
    rr: float = 2.0
    regime_sma_days: int = 200
    backtest_days: int = 730
    oos_share: float = 0.3
    min_trades_oos: int = 20
    min_pf_oos: float = 1.2
    min_expectancy_r: float = 0.05
    min_pf_is: float = 1.0
    slippage_pct: float = 0.02
    report_max_age_days: int = 8


def _num(data: dict[str, Any], key: str, default: float, low: float, high: float) -> float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= float(value) <= high:
        raise ValueError(f"trading.yaml: playbook.{key} außerhalb {low}–{high}")
    return float(value)


def load_playbook_config(path: Path) -> PlaybookConfig | None:
    """The ``playbook:`` section of the protected ``trading.yaml``; missing → None (no scanner)."""
    data = yaml.safe_load(path.read_text("utf-8"))
    section = data.get("playbook") if isinstance(data, dict) else None
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError("trading.yaml: playbook muss eine Liste von Werten sein")
    enabled = tuple(str(s) for s in section.get("enabled") or [])
    if any(s not in SETUPS for s in enabled):
        raise ValueError(f"trading.yaml: playbook.enabled nur aus {list(SETUPS)}")
    return PlaybookConfig(
        enabled=enabled,
        rr=_num(section, "rr", 2.0, 1.5, 5.0),
        regime_sma_days=int(_num(section, "regime_sma_days", 200, 20, 400)),
        backtest_days=int(_num(section, "backtest_days", 730, 90, 1500)),
        oos_share=_num(section, "oos_share", 0.3, 0.2, 0.5),
        min_trades_oos=int(_num(section, "min_trades_oos", 20, 10, 500)),
        min_pf_oos=_num(section, "min_pf_oos", 1.2, 1.0, 5.0),
        min_expectancy_r=_num(section, "min_expectancy_r", 0.05, 0.0, 2.0),
        min_pf_is=_num(section, "min_pf_is", 1.0, 0.5, 5.0),
        slippage_pct=_num(section, "slippage_pct", 0.02, 0.0, 1.0),
        report_max_age_days=int(_num(section, "report_max_age_days", 8, 1, 31)),
    )


# --- candles --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Bar:
    t: datetime  # open time, UTC
    o: float
    h: float
    l: float  # noqa: E741 — OHLC naming
    c: float
    v: float


def _page(fetch: Download, url: str, what: str = "Kerzen") -> object:
    for pause in (*PAGE_RETRIES, None):
        try:
            return json.loads(fetch(url, timeout_s=10.0).decode("utf-8"))
        except (SourceError, ValueError, UnicodeDecodeError):
            if pause is None:
                raise TradingError(f"{what} gerade nicht verfügbar (Binance).") from None
            _sleep(pause)
    raise AssertionError("unreachable")


def fetch_bars(
    symbol: str,
    interval: str,
    start: datetime,
    end: datetime,
    *,
    fetch: Download = download,
) -> list[Bar]:
    """Finished Binance candles opening in [start, end) — public, no key. A broken page stops the fetch:
    a backtest or scan on a history with holes would be a guess (``TradingError``)."""
    code = SYMBOLS.get(symbol)
    if code is None or interval not in STEP:
        raise TradingError(f"{symbol}/{interval} gibt es hier nicht.")
    step = STEP[interval]
    bars: list[Bar] = []
    cursor = start
    for _ in range(MAX_FETCH_PAGES):
        if cursor >= end:
            break
        url = BINANCE_KLINES.format(
            symbol=code, interval=interval, start=int(cursor.timestamp() * 1000), limit=MAX_CANDLES
        )
        rows = _page(fetch, url)
        if not isinstance(rows, list) or not rows:
            break
        page: list[Bar] = []
        for row in rows:
            try:
                opened = datetime.fromtimestamp(int(row[0]) / 1000, UTC)
                o, h, low, c, v = (float(row[k]) for k in (1, 2, 3, 4, 5))
            except (ValueError, TypeError, IndexError, OverflowError, OSError):
                raise TradingError("Binance-Kerze unlesbar — kein Test auf lückenhaften Daten.") from None
            if not all(math.isfinite(x) and x >= 0 for x in (o, h, low, c, v)) or not (
                0 < low <= min(o, c) <= max(o, c) <= h
            ):
                raise TradingError("Binance-Kerze unplausibel — kein Test auf lückenhaften Daten.")
            if opened < cursor or opened + step > end:
                continue
            page.append(Bar(opened, o, h, low, c, v))
        if not page:
            break
        bars.extend(page)
        cursor = page[-1].t + step
        if len(rows) < MAX_CANDLES:
            break
    for a, b in zip(bars, bars[1:], strict=False):
        if b.t - a.t != step:
            raise TradingError("Kerzen-Historie hat Lücken — kein Test auf lückenhaften Daten.")
    # complete at both ends too (Codex): a missing newest daily candle would carry an old regime forward
    first, last = _ceil(start, step), _floor(end, step) - step
    if last >= first and (not bars or bars[0].t != first or bars[-1].t != last):
        raise TradingError("Kerzen-Historie unvollständig — kein Test auf lückenhaften Daten.")
    return bars


CACHE_KEEP = timedelta(days=1100)


def _plausible(bar: Bar) -> bool:
    values = (bar.o, bar.h, bar.l, bar.c, bar.v)
    return (
        all(math.isfinite(x) and x >= 0 for x in values)
        and 0 < bar.l <= min(bar.o, bar.c) <= max(bar.o, bar.c) <= bar.h
    )


def _read_cache(path: Path, step: timedelta) -> list[Bar]:
    """The kept candles — or none at all when anything about the file is off (it is fetched again, never
    trusted half): unreadable, implausible, unordered or with a hole."""
    try:
        rows = json.loads(path.read_text("utf-8"))
        if not isinstance(rows, list) or not all(isinstance(r, list) and len(r) == 6 for r in rows):
            return []
        bars = [
            Bar(datetime.fromtimestamp(int(r[0]) / 1000, UTC), *(float(r[k]) for k in range(1, 6)))
            for r in rows
        ]
    except (OSError, ValueError, TypeError, IndexError, KeyError, OverflowError):
        return []
    if not all(_plausible(b) for b in bars) or any(
        b.t - a.t != step for a, b in zip(bars, bars[1:], strict=False)
    ):
        return []
    return bars


def _write_cache(path: Path, bars: Sequence[Bar]) -> None:
    rows = [[int(b.t.timestamp() * 1000), b.o, b.h, b.l, b.c, b.v] for b in bars]
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(rows, out, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def cached_bars(
    symbol: str, interval: str, start: datetime, end: datetime, cache: Path, *, fetch: Download = download
) -> list[Bar]:
    """``fetch_bars`` with a disk cache: the kept candles that cover ``start`` + only the newer ones from
    Binance (same checks: complete at both ends, no hole). A cache that does not reach back far enough is
    ignored."""
    code = SYMBOLS.get(symbol)
    if code is None or interval not in STEP:
        raise TradingError(f"{symbol}/{interval} gibt es hier nicht.")
    step = STEP[interval]
    path = cache / f"klines-{code}-{interval}.json"
    first, last = _ceil(start, step), _floor(end, step) - step
    if last < first:  # no complete candle in the window: nothing to keep either
        return fetch_bars(symbol, interval, start, end, fetch=fetch)
    kept = [b for b in _read_cache(path, step) if b.t <= last]  # never one closing after ``end`` (Codex)
    if kept and kept[0].t <= first <= kept[-1].t + step:
        newer = (
            [] if kept[-1].t >= last else fetch_bars(symbol, interval, kept[-1].t + step, end, fetch=fetch)
        )
        bars = [b for b in kept if b.t >= first] + newer
    else:
        bars = fetch_bars(symbol, interval, start, end, fetch=fetch)
    if last >= first and (not bars or bars[0].t != first or bars[-1].t != last):
        raise TradingError("Kerzen-Historie unvollständig — kein Test auf lückenhaften Daten.")
    if any(b.t - a.t != step for a, b in zip(bars, bars[1:], strict=False)):
        raise TradingError("Kerzen-Historie hat Lücken — kein Test auf lückenhaften Daten.")
    if bars:
        older = [b for b in kept if bars[0].t - CACHE_KEEP <= b.t < bars[0].t]
        with contextlib.suppress(OSError):  # a full disk costs the next round time, never this one
            _write_cache(path, older + bars)
    return bars


def fetch_funding(
    symbol: str, start: datetime, end: datetime, *, fetch: Download = download
) -> list[tuple[datetime, float]]:
    """Settled funding rates of ``symbol``'s perpetual in [start, end), in basis points per period (1 =
    0.01 %). Unreadable or implausible → ``TradingError``: a rule is never judged on made-up positioning."""
    code = SYMBOLS.get(symbol)
    if code is None:
        raise TradingError(f"{symbol} gibt es hier nicht.")
    out: list[tuple[datetime, float]] = []
    cursor = start
    for _ in range(MAX_FETCH_PAGES):  # noqa: B007 — the else below: never a silently cut history
        if cursor >= end:
            break
        rows = _page(
            fetch, BINANCE_FUNDING.format(symbol=code, start=int(cursor.timestamp() * 1000)), "Funding"
        )
        if not isinstance(rows, list):  # an error object ({"code": …}) is no end of the data (Codex)
            raise TradingError("Binance-Funding unlesbar — kein Test auf lückenhaften Daten.")
        if not rows:
            break
        newest = cursor
        for row in rows:
            try:
                at = datetime.fromtimestamp(int(row["fundingTime"]) / 1000, UTC)
                bps = float(row["fundingRate"]) * 10_000
            except (ValueError, TypeError, KeyError, OverflowError, OSError):
                raise TradingError("Binance-Funding unlesbar — kein Test auf lückenhaften Daten.") from None
            if not math.isfinite(bps) or abs(bps) > 1000:  # beyond ±10 % per period is no real reading
                raise TradingError("Binance-Funding unplausibel — kein Test auf lückenhaften Daten.")
            if out and at <= out[-1][0]:
                raise TradingError("Binance-Funding nicht in zeitlicher Folge.")
            newest = at
            if cursor <= at < end:
                out.append((at, bps))
        cursor = newest + timedelta(milliseconds=1)
        if len(rows) < FUNDING_PAGE or newest >= end:
            break
    else:
        raise TradingError("Binance-Funding: zu viele Seiten — kein Test auf lückenhaften Daten.")
    return out


def fetch_open_interest(
    symbol: str, start: datetime, end: datetime, *, fetch: Download = download
) -> list[tuple[datetime, float]]:
    """Open interest of ``symbol``'s perpetual (Bybit, in coins) at 4-hour snapshots in [start, end). Bybit
    pages from the newest back; unreadable, implausible or too many pages → ``TradingError``."""
    code = SYMBOLS.get(symbol)
    if code is None:
        raise TradingError(f"{symbol} gibt es hier nicht.")
    seen: dict[datetime, float] = {}
    cursor = ""
    bad = "Bybit-Open-Interest unlesbar — kein Test auf lückenhaften Daten."
    for _ in range(OI_PAGES):
        url = BYBIT_OI.format(
            symbol=code, start=int(start.timestamp() * 1000), end=int(end.timestamp() * 1000) - 1,
            cursor=f"&cursor={cursor}" if cursor else "",
        )  # fmt: skip
        data = _page(fetch, url, "Open Interest")
        try:
            if data["retCode"] != 0:  # type: ignore[index]
                raise TradingError(bad)
            result = data["result"]  # type: ignore[index]
            rows, cursor = result["list"], result.get("nextPageCursor", "")
            if cursor is None:
                cursor = ""
            # exact types (Codex): a 0/False/{} cursor or a dict of rows is no end of the data
            if not isinstance(rows, list) or not isinstance(cursor, str) or (cursor and not rows):
                raise TradingError(bad)
            for row in rows:
                at = datetime.fromtimestamp(int(row["timestamp"]) / 1000, UTC)
                oi = float(row["openInterest"])
                if not math.isfinite(oi) or oi <= 0 or seen.get(at, oi) != oi:
                    raise TradingError("Bybit-Open-Interest unplausibel — kein Test auf lückenhaften Daten.")
                if start <= at < end:
                    seen[at] = oi
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, OSError):
            raise TradingError(bad) from None
        if not isinstance(cursor, str) or (cursor and not _CURSOR.fullmatch(cursor)):
            raise TradingError(bad)
        if not rows or not cursor:
            break
    else:
        raise TradingError("Bybit-Open-Interest: zu viele Seiten — kein Test auf lückenhaften Daten.")
    return sorted(seen.items())


def _known_before(prep: Prepared, series: Sequence[tuple[datetime, float]]) -> list[float | None]:
    """Per candle the newest value stamped BEFORE it closed (one stamped right at the close counts for the
    next candle — backtest and scanner see exactly the same), None when there was none within a day."""
    values: list[float | None] = []
    j = -1
    for bar in prep.bars:
        closed = bar.t + prep.step
        while j + 1 < len(series) and series[j + 1][0] < closed:
            j += 1
        values.append(series[j][1] if j >= 0 and closed - series[j][0] <= POSITION_STALE else None)
    return values


def with_funding(prep: Prepared, rates: Sequence[tuple[datetime, float]]) -> Prepared:
    return replace(prep, funding=_known_before(prep, rates))


def with_open_interest(prep: Prepared, snapshots: Sequence[tuple[datetime, float]]) -> Prepared:
    return replace(prep, oi=_known_before(prep, snapshots))


def with_positioning(prep: Prepared, symbol: str, end: datetime, *, fetch: Download = download) -> Prepared:
    """Funding + open interest for the setup lab's positioning features, from a day before the 1st candle."""
    start = prep.bars[0].t - POSITION_STALE
    prep = with_funding(prep, fetch_funding(symbol, start, end, fetch=fetch))
    return with_open_interest(prep, fetch_open_interest(symbol, start, end, fetch=fetch))


def _floor(moment: datetime, step: timedelta) -> datetime:
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    return epoch + ((moment - epoch) // step) * step


def _ceil(moment: datetime, step: timedelta) -> datetime:
    down = _floor(moment, step)
    return down if down == moment else down + step


# --- indicators -----------------------------------------------------------------------------------------
def ema(values: Sequence[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < n:
        return out
    k = 2 / (n + 1)
    current = sum(values[:n]) / n
    out[n - 1] = current
    for i in range(n, len(values)):
        current = values[i] * k + current * (1 - k)
        out[i] = current
    return out


def sma(values: Sequence[float], n: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    total = 0.0
    for i, value in enumerate(values):
        total += value
        if i >= n:
            total -= values[i - n]
        if i >= n - 1:
            out[i] = total / n
    return out


def atr(bars: Sequence[Bar], n: int = 14) -> list[float | None]:
    """Wilder's average true range."""
    out: list[float | None] = [None] * len(bars)
    trs: list[float] = []
    current: float | None = None
    for i, bar in enumerate(bars):
        prev = bars[i - 1].c if i else bar.c
        tr = max(bar.h - bar.l, abs(bar.h - prev), abs(bar.l - prev))
        trs.append(tr)
        if i == n - 1:
            current = sum(trs) / n
        elif current is not None:
            current = (current * (n - 1) + tr) / n
        out[i] = current
    return out


@dataclass
class Prepared:
    bars: list[Bar]
    ema20: list[float | None]
    ema50: list[float | None]
    ema200: list[float | None]
    atr14: list[float | None]
    vol20: list[float | None]
    regime: list[bool | None]  # last finished daily close above its N-day average (None = unknown)
    step: timedelta = timedelta(hours=1)
    funding: list[float | None] = field(default_factory=list)
    oi: list[float | None] = field(default_factory=list)  # open interest in coins (``with_open_interest``)


def prepare(
    hourly: list[Bar], daily: list[Bar], regime_days: int = 200, step: timedelta = STEP["1h"]
) -> Prepared:
    """``step``: the candles' length — hourly by default, 15 minutes for the setup lab's short rules."""
    closes = [b.c for b in hourly]
    day_sma = sma([b.c for b in daily], regime_days)
    regime: list[bool | None] = []
    j = -1
    for bar in hourly:
        closed_at = bar.t + step
        while j + 1 < len(daily) and daily[j + 1].t + STEP["1d"] <= closed_at:
            j += 1  # the newest daily candle that had finished when this hour closed — never a later one
        average = day_sma[j] if j >= 0 else None
        regime.append(None if average is None else daily[j].c > average)
    return Prepared(
        hourly,
        ema(closes, 20),
        ema(closes, 50),
        ema(closes, 200),
        atr(hourly),
        sma([b.v for b in hourly], 20),
        regime,
        step,
    )


def coarser(prep: Prepared, hours: int) -> Prepared:
    """Candles of ``hours`` × the candle length of ``prep`` (hourly → 4h with 4, 15 min → 30 min with 2):
    UTC-aligned buckets, complete ones only (a gap drops the bucket, never a candle made of a hole). The
    regime of a bucket is the regime when its LAST candle closed — the same daily close was known then;
    indicators are computed on the coarse candles."""
    step = prep.step * hours
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    bars: list[Bar] = []
    regime: list[bool | None] = []
    funding: list[float | None] = []  # the bucket closes with its last hour: that hour's value, the same rate
    oi: list[float | None] = []
    k, n = 0, len(prep.bars)
    while k < n:
        first = prep.bars[k]
        if (
            (first.t - epoch) % step
            or k + hours > n
            or prep.bars[k + hours - 1].t != first.t + step - prep.step
        ):
            k += 1
            continue
        chunk = prep.bars[k : k + hours]
        bars.append(
            Bar(first.t, first.o, max(b.h for b in chunk), min(b.l for b in chunk), chunk[-1].c,
                sum(b.v for b in chunk))
        )  # fmt: skip
        regime.append(prep.regime[k + hours - 1])
        if prep.funding:
            funding.append(prep.funding[k + hours - 1])
        if prep.oi:
            oi.append(prep.oi[k + hours - 1])
        k += hours
    closes = [b.c for b in bars]
    return Prepared(
        bars, ema(closes, 20), ema(closes, 50), ema(closes, 200), atr(bars), sma([b.v for b in bars], 20),
        regime, step, funding, oi,
    )  # fmt: skip


# --- the setups -----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Signal:
    setup: str
    symbol: str
    bar_open: datetime  # open time of the finished candle that gave the signal
    entry_ref: float  # its close
    stop: float
    target: float
    reason: str


def detect(prep: Prepared, i: int, symbol: str, rr: float, setups: Sequence[str] = SETUPS) -> list[Signal]:
    """Signals on the FINISHED candle ``i`` — only data up to and including ``i`` is used."""
    if i < WARMUP or i >= len(prep.bars):
        return []
    bar = prep.bars[i]
    e20, e50, e200, a, v20 = prep.ema20[i], prep.ema50[i], prep.ema200[i], prep.atr14[i], prep.vol20[i - 1]
    if None in (e20, e50, e200, a, v20) or prep.regime[i] is not True or not a:
        return []  # defence first: no long while the daily close is under its 200-day average
    assert e20 is not None and e50 is not None and e200 is not None and a is not None and v20 is not None
    found: list[Signal] = []

    def add(setup: str, stop: float, why: str) -> None:
        risk = bar.c - stop
        if setup in setups and 0.5 * a <= risk <= 3 * a:  # a stop inside the noise or miles away: no setup
            found.append(Signal(setup, symbol, bar.t, bar.c, stop, bar.c + rr * risk, why))

    span = bar.h - bar.l
    # Setup 3 — trend pullback: rising structure, the candle dips into the 20-EMA and closes back above it
    if e20 > e50 > e200 and bar.c > e200 and bar.l <= e20 * 1.001 and bar.c > e20 and bar.c > bar.o:
        low5 = min(b.l for b in prep.bars[i - 4 : i + 1])
        add("trend_pullback", low5 - 0.2 * a, "Pullback an die steigende 20-EMA, Schluss darüber")
    # Setup 1 + SMC — sweep & reclaim: the low of the last two days is taken and won back in one candle
    level = min(b.l for b in prep.bars[i - 48 : i])  # the two days BEFORE this candle (Codex)
    lower_wick = min(bar.o, bar.c) - bar.l
    if bar.l < level < bar.c and span > 0 and lower_wick >= 0.5 * span:
        add("sweep_reclaim", bar.l - 0.2 * a, "Tief der letzten 2 Tage gesweept und zurückerobert")
    # Setup 2 + VCP — volume breakout out of a tight one-day range
    window = prep.bars[i - 24 : i]
    top, bottom = max(b.h for b in window), min(b.l for b in window)
    if (
        top - bottom <= 4 * a
        and bar.c > top
        and bar.v >= 2 * v20
        and span > 0
        and (bar.h - bar.c) <= 0.3 * span
    ):
        add("volume_breakout", top - 0.5 * a, "Ausbruch aus enger Tagesrange mit ≥ 2× Volumen")
    return found


# --- backtest -------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class SimTrade:
    setup: str
    symbol: str
    entry_at: datetime
    exit_at: datetime
    r: float  # result in R after fees + slippage
    reason: str  # Ziel | Stop | Ende (still open at the end of the history: valued at the last close)
    money: float | None = None  # P&L in units of the starting equity (1.0) — the account's real curve
    equity_after: float | None = None  # the simulated account right after this exit


@dataclass(frozen=True)
class Costs:
    """Noah 22.11. („Ja, Limit-Orders“, OKX fees): the entry is a limit buy at the signal candle's close and
    the target a resting limit sell — both maker, no slippage; the stop is a market order (taker +
    slippage). The paper desk (``trading.PaperDesk.place_limit``) fills exactly the same way. Fractions, not
    percent."""

    maker: float
    taker: float
    slip: float


def costs(cfg: PlaybookConfig, trading: TradingConfig) -> Costs:
    return Costs(float(trading.maker_fee_pct) / 100, float(trading.fee_pct) / 100, cfg.slippage_pct / 100)


def fill_entry(bar: Bar, limit: float, c: Costs) -> tuple[float, float, bool] | None:
    """(entry price, entry fee, resting) of a limit buy at ``limit`` placed at ``bar``'s open; None = it
    never filled (the price did not trade BELOW it) — then there is no trade. A candle opening under the limit
    would take liquidity: filled at the open as a market order (taker + slippage)."""
    if bar.o < limit:
        return bar.o * (1 + c.slip), c.taker, False
    if bar.l < limit:
        return limit, c.maker, True
    return None


def fill_exit(
    bar: Bar, stop: float, target: float, c: Costs, *, target_ok: bool = True
) -> tuple[float, float, str] | None:
    """(exit price, exit fee, reason) in ``bar``: the stop first (also when both were touched), the target
    only when the price traded ABOVE it (a resting sell is not filled by a touch). ``target_ok`` False in the
    candle a resting entry filled in: which came first inside it is unknown."""
    if bar.l <= stop:
        return min(stop, bar.o) * (1 - c.slip), c.taker, "Stop"
    if target_ok and bar.h > target:
        return target, c.maker, "Ziel"
    return None


def _unit_risk(entry: float, stop: float, fee_in: float, c: Costs) -> float:
    """The same formula as the paper risk gate: distance to the SLIPPED stop fill + the fee in + the (taker)
    fee at the stop (Codex 37.06: the stop is a market order and fills worse by the slippage)."""
    stop_fill = stop * (1 - c.slip)
    return (entry - stop_fill) + fee_in * entry + c.taker * stop_fill


def r_multiple(
    entry: float, stop: float, exit_price: float, fee_in: float, fee_out: float, c: Costs
) -> float:
    return ((exit_price - entry) - fee_in * entry - fee_out * exit_price) / _unit_risk(entry, stop, fee_in, c)


def entry_ok(entry: float, stop: float, target: float, fee_in: float, c: Costs, min_rr: float) -> bool:
    """What the paper gate would accept at this entry: stop below, reward/risk after both fees ≥ min_rr."""
    risk = _unit_risk(entry, stop, fee_in, c)
    reward = (target - entry) - fee_in * entry - c.maker * target
    return entry > stop and risk > 0 and reward / risk >= min_rr


def simulate(
    preps: dict[str, Prepared],
    setup: str,
    cfg: PlaybookConfig,
    trading: TradingConfig,
    detector: Callable[[Prepared, int, str], list[Signal]] | None = None,
) -> list[SimTrade]:
    """One spot account, every market, in time order (Codex): a signal on candle i enters at the open of
    i+1 (+ slippage) if the paper gate would allow it THEN — session window, max trades per Berlin day
    (counted on the entry day), the daily loss stop (realised money on the Berlin exit day), the cool-down
    after a loss, one trade per market, and the gate's sizing: ``risk_pct`` of the closed equity at risk,
    capped by the cash not bound in open trades (no leverage). Each candle of an open trade checks the stop
    first, then the target. ``SimTrade.r`` is the result in units of the FULL configured risk at entry, so a
    cash-capped trade counts smaller — exactly what the account would see."""
    c = costs(cfg, trading)
    symbols = list(preps)
    length = min(len(p.bars) for p in preps.values())
    for p in preps.values():
        if p.bars[length - 1].t != preps[symbols[0]].bars[length - 1].t:
            raise TradingError("Märkte haben verschiedene Zeitachsen — kein gemeinsamer Test.")
    trades: list[SimTrade] = []
    open_: dict[
        str, tuple[Signal, float, datetime, float, float, float, bool]
    ] = {}  # signal, entry, time, qty, risk money, entry fee, resting
    entries_per_day: dict[Any, int] = {}
    realised: list[tuple[datetime, float]] = []  # (exit time, money)
    equity = 1.0  # closed equity, as the paper gate counts it
    for i in range(WARMUP + 1, length):
        # 1. entries at the open of candle i — decided only from what was known at that moment. A limit
        # order that never fills held its place among today's trades and its cash until the candle ended,
        # like a waiting paper order
        waiting, reserved = 0, 0.0
        for symbol in symbols:
            if symbol in open_:
                continue
            signals = (
                detector(preps[symbol], i - 1, symbol)
                if detector is not None
                else detect(preps[symbol], i - 1, symbol, cfg.rr, (setup,))
            )
            if not signals:
                continue
            signal = signals[0]
            bar = preps[symbol].bars[i]
            local = bar.t.astimezone(BERLIN)
            day = local.date()
            day_loss = sum(m for t, m in realised if t <= bar.t and t.astimezone(BERLIN).date() == day)
            last_loss = max((t for t, m in realised if m < 0 and t <= bar.t), default=None)
            # the paper account's earned tier (1 → 2 → 5 %, daily stop 3 × that) from the closed record, so
            # the backtest sizes like the account it validates (Codex 37.17); equity is 1.0-based here
            risk_pct = float(
                risk_tier(
                    [Decimal(str(m)) for t, m in sorted(realised) if t <= bar.t], Decimal(1), trading.risk_pct
                )
            )
            daily_loss_pct = risk_pct * DAILY_LOSS_FACTOR
            if trading.session is not None and not trading.session[0] <= local.time() < trading.session[1]:
                continue
            if last_loss is not None and bar.t - last_loss < trading.cooldown_after_loss:
                continue
            if entries_per_day.get(day, 0) + waiting >= trading.max_trades_per_day or day_loss <= -(
                equity * daily_loss_pct / 100
            ):
                continue
            limit = signal.entry_ref
            resting = bar.o >= limit
            entry, fee_in = (limit, c.maker) if resting else (bar.o * (1 + c.slip), c.taker)
            if not entry_ok(entry, signal.stop, signal.target, fee_in, c, float(trading.min_rr)):
                continue  # the gate would refuse it (gap through the stop, too little left after fees)
            per_unit = _unit_risk(entry, signal.stop, fee_in, c)
            cost = entry * (1 + fee_in)
            bound = reserved + sum(q * e * (1 + f) for _, e, _, q, _, f, _ in open_.values())
            wanted = min(  # the paper gate's normal size: 1 % risk, capped at max_position_pct of the account
                equity * risk_pct / 100 / per_unit,
                equity * float(trading.max_position_pct) / 100 / cost,
            )
            qty = min(wanted, max(equity - bound, 0.0) / cost)
            if qty <= 0 or qty < wanted * float(MIN_SIZE_SHARE):
                continue  # no (or too little) free cash (spot, no leverage) — the paper gate's rule
            risk_money = qty * per_unit  # R against the risk actually taken — the paper trade's ``risk``
            if fill_entry(bar, limit, c) is None:
                waiting, reserved = waiting + 1, reserved + qty * entry * (1 + fee_in)
                continue  # the price never traded below the limit: no trade
            open_[symbol] = (signal, entry, bar.t, qty, risk_money, fee_in, resting)
            entries_per_day[day] = entries_per_day.get(day, 0) + 1
        # 2. candle i for every open trade (also the one entered at its open)
        for symbol in list(open_):
            signal, entry, entered, qty, risk_money, fee_in, resting = open_[symbol]
            bar = preps[symbol].bars[i]
            hit = fill_exit(bar, signal.stop, signal.target, c, target_ok=not (resting and entered == bar.t))
            if (
                hit is None
                and trading.max_hold is not None
                and bar.t + preps[symbol].step - entered >= trading.max_hold
            ):
                hit = bar.c * (1 - c.slip), c.taker, "Zeit"
            if hit is None:
                continue
            exit_price, fee_out, reason = hit
            exit_at = bar.t + preps[symbol].step
            money = qty * ((exit_price - entry) - fee_in * entry - fee_out * exit_price)
            equity += money
            r = money / risk_money
            trades.append(SimTrade(setup, symbol, entered, exit_at, r, reason, money, equity))
            realised.append((exit_at, money))
            del open_[symbol]
    # still open at the end (Codex): valued at the last close with slippage + fee — an open loss counts too
    for symbol, (_signal, entry, entered, qty, risk_money, fee_in, _resting) in open_.items():
        bar = preps[symbol].bars[length - 1]
        exit_price = bar.c * (1 - c.slip)
        money = qty * ((exit_price - entry) - fee_in * entry - c.taker * exit_price)
        equity += money
        trades.append(
            SimTrade(
                setup, symbol, entered, bar.t + preps[symbol].step, money / risk_money, "Ende", money, equity
            )
        )
    return trades


def stats(trades: Sequence[SimTrade], risk_pct: float = 1.0) -> dict[str, Any]:
    """Full precision (the gate judges these); ``profit_factor`` None = not measurable (no trades or no
    loss — then ``no_losses`` says which). Rounded only for display."""
    wins = [t.r for t in trades if t.r > 0]
    losses = [t.r for t in trades if t.r <= 0]
    gross_loss = -sum(losses)
    ordered = sorted(trades, key=lambda t: t.exit_at)
    real = bool(ordered) and all(t.money is not None and t.equity_after is not None for t in ordered)
    # the simulator's own account curve (Codex): simultaneous trades lose against the same equity, and a
    # period (e.g. the test part) starts from the balance the account really had then
    equity = peak = (ordered[0].equity_after or 0.0) - (ordered[0].money or 0.0) if real else 1.0
    max_dd = 0.0
    for trade in ordered:
        equity = (trade.equity_after or 0.0) if real else equity * (1 + risk_pct / 100 * trade.r)
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak if peak > 0 else 0.0)
    return {
        "trades": len(trades),
        "win_rate_pct": 100 * len(wins) / len(trades) if trades else None,
        "profit_factor": sum(wins) / gross_loss if gross_loss > 0 else None,
        "no_losses": bool(trades) and gross_loss == 0,
        "expectancy_r": sum(t.r for t in trades) / len(trades) if trades else None,
        "total_r": sum(t.r for t in trades),
        "max_drawdown_pct": 100 * max_dd,
    }


def pf_text(part: dict[str, Any]) -> str:
    if part.get("profit_factor") is not None:
        return f"{part['profit_factor']:.2f}"
    return "∞ (kein Verlust)" if part.get("no_losses") else "unklar"


def _pf_at_least(part: dict[str, Any], threshold: float) -> bool:
    pf = part.get("profit_factor")
    return (pf is not None and pf >= threshold) or (pf is None and part.get("no_losses") is True)


def judge(is_stats: dict[str, Any], oos_stats: dict[str, Any], cfg: PlaybookConfig) -> list[str]:
    """Every reason a setup is NOT allowed to trade (empty = active) — on full-precision numbers."""
    why = []
    if oos_stats["trades"] < cfg.min_trades_oos:
        why.append(f"zu wenige Test-Trades ({oos_stats['trades']} < {cfg.min_trades_oos})")
    if not _pf_at_least(oos_stats, cfg.min_pf_oos):
        why.append(f"Profit-Faktor im Test {pf_text(oos_stats)} < {cfg.min_pf_oos}")
    exp = oos_stats.get("expectancy_r")
    if exp is None or exp < cfg.min_expectancy_r:
        shown = "unklar" if exp is None else f"{exp:.3f}"
        why.append(f"Erwartung im Test {shown} R < {cfg.min_expectancy_r} R")
    if not _pf_at_least(is_stats, cfg.min_pf_is):
        why.append(f"verliert schon im Lern-Teil (PF {pf_text(is_stats)})")
    return why


def fingerprint(cfg: PlaybookConfig, trading: TradingConfig) -> str:
    """Everything the test result depends on (Codex): change a rule → the old pass no longer counts."""
    rules = asdict(cfg)
    rules.pop("enabled")  # which setups run is checked separately; the result per setup stays valid
    rules.pop("report_max_age_days")
    session = None if trading.session is None else [t.isoformat() for t in trading.session]
    rules.update(
        strategy=STRATEGY_VERSION,
        fee_pct=str(trading.fee_pct),
        maker_fee_pct=str(trading.maker_fee_pct),
        min_rr=str(trading.min_rr),
        risk_pct=str(trading.risk_pct),
        max_position_pct=str(trading.max_position_pct),
        daily_loss_pct=str(trading.daily_loss_pct),
        max_trades_per_day=trading.max_trades_per_day,
        max_hold_h=None if trading.max_hold is None else trading.max_hold.total_seconds() / 3600,
        cooldown_min=trading.cooldown_after_loss.total_seconds() / 60,
        session=session,
        allowlist=list(trading.allowlist),
    )
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()


def load_history(
    cfg: PlaybookConfig,
    trading: TradingConfig,
    *,
    fetch: Download = download,
    clock: Clock = system_clock,
    allowed: Callable[[], bool] = lambda: True,
    warmup_hours: int = WARMUP,
    positioning: bool = False,
    interval: str = "1h",
    cache: Path | None = None,
) -> tuple[dict[str, Prepared], dict[str, list[str]], datetime]:
    """Every allowlisted market's candles (complete, no holes) + where the test part starts.
    ``warmup_hours``: CANDLES before the window (the setup lab's 4h rules need more, ``EXTRA_WARMUP``).
    ``positioning``: the setup lab's funding + open interest too (``with_positioning``). ``interval``: the
    candle length (22.11.: "15m" for the lab's short rules; the window and the split stay the same)."""
    step = STEP[interval]
    now = clock().replace(minute=0, second=0, microsecond=0)
    start = now - timedelta(days=cfg.backtest_days)
    preps: dict[str, Prepared] = {}
    ranges: dict[str, list[str]] = {}
    for symbol in trading.allowlist:
        if not allowed():
            raise TradingError("Backtest abgebrochen.")
        since = start - step * warmup_hours
        day_end = now.replace(hour=0)
        try:
            hourly = (
                cached_bars(symbol, interval, since, now, cache, fetch=fetch)
                if cache is not None
                else fetch_bars(symbol, interval, since, now, fetch=fetch)
            )
            daily = fetch_bars(
                symbol, "1d", start - timedelta(days=cfg.regime_sma_days + 5), day_end, fetch=fetch
            )
        except TradingError as exc:
            raise TradingError(f"{symbol}: {exc}") from None
        if len(hourly) < WARMUP + 500 or len(daily) < cfg.regime_sma_days:
            raise TradingError(f"Zu wenig Historie für {symbol}.")
        ranges[symbol] = [to_wire(hourly[0].t), to_wire(hourly[-1].t + step)]
        preps[symbol] = prepare(hourly, daily, cfg.regime_sma_days, step)
        if positioning:
            preps[symbol] = with_positioning(preps[symbol], symbol, now, fetch=fetch)
    return preps, ranges, start + (now - start) * (1 - cfg.oos_share)


def in_sample(trades: Sequence[SimTrade], cut: datetime) -> list[SimTrade]:
    """Entered AND closed before the split: an earlier entry must not earn its result in the test period."""
    return [t for t in trades if t.entry_at < cut and t.exit_at <= cut]


def out_of_sample(trades: Sequence[SimTrade], cut: datetime) -> list[SimTrade]:
    return [t for t in trades if t.entry_at >= cut]


def backtest(
    cfg: PlaybookConfig,
    trading: TradingConfig,
    *,
    fetch: Download = download,
    clock: Clock = system_clock,
    allowed: Callable[[], bool] = lambda: True,
) -> dict[str, Any]:
    """Simulate every setup over all allowlisted markets as one account, split by time, judge. ``allowed``
    stops between markets ("Ace stopp")."""
    preps, ranges, cut = load_history(cfg, trading, fetch=fetch, clock=clock, allowed=allowed)
    risk = float(trading.risk_pct)
    setups: dict[str, Any] = {}
    for setup in SETUPS:
        if not allowed():
            raise TradingError("Backtest abgebrochen.")
        mine = simulate(preps, setup, cfg, trading)
        is_stats, oos_stats = stats(in_sample(mine, cut), risk), stats(out_of_sample(mine, cut), risk)
        why = judge(is_stats, oos_stats, cfg)
        if setup not in cfg.enabled:
            why.insert(0, "in trading.yaml ausgeschaltet")
        setups[setup] = {
            "name": SETUP_DE[setup],
            "in_sample": is_stats,
            "out_of_sample": oos_stats,
            "all": stats(mine, risk),
            "active": not why,
            "why_not": why,
        }
    return {
        "schema": 1,
        "generated_at": to_wire(clock()),
        "fingerprint": fingerprint(cfg, trading),
        "split_at": to_wire(cut),
        "ranges": ranges,
        "config": asdict(cfg),
        "fee_pct": float(trading.fee_pct),
        "setups": setups,
        "method": (
            f"1h-Kerzen Binance, ein Konto über alle {len(trading.allowlist)} Märkte (nie einzeln "
            "herausgepickt), Einstieg nächste Kerze + Schlupf, Gebühren "
            "beidseitig, Stop vor Ziel in einer Kerze, Handelszeit + Tageslimits; 70 % Lernen / 30 % Test. "
            "News-Regel nicht nachspielbar."
        ),
    }


def save_report(report: dict[str, Any], path: Path, allowed: Callable[[], bool] = lambda: True) -> bool:
    """Atomic, with its own temporary file (two writers never share one); "Ace stopp" before the write or
    right before the replacement → nothing published (False)."""
    if not allowed():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(report, ensure_ascii=False, indent=1, allow_nan=False))
        if not allowed():
            os.unlink(name)
            return False
        os.replace(name, path)
        return True
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def load_report(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == 1 else None


def report_age(report: dict[str, Any] | None, now: datetime) -> timedelta | None:
    try:
        return now - from_wire(str(report["generated_at"])) if report else None
    except (KeyError, ValueError, TypeError):
        return None


def active_setups(
    report: dict[str, Any] | None, cfg: PlaybookConfig, trading: TradingConfig, now: datetime
) -> set[str]:
    """Setups the scanner may use now: in ``enabled``, passed the test under EXACTLY today's rules
    (fingerprint), report fresh — anything else → none (fail-closed)."""
    age = report_age(report, now)
    if report is None or age is None or not timedelta(0) <= age <= timedelta(days=cfg.report_max_age_days):
        return set()
    if report.get("fingerprint") != fingerprint(cfg, trading):
        return set()
    setups = report.get("setups") or {}
    return {s for s in cfg.enabled if isinstance(setups.get(s), dict) and setups[s].get("active") is True}


# --- the live scan --------------------------------------------------------------------------------------
def scan(
    symbol: str,
    cfg: PlaybookConfig,
    active: set[str],
    *,
    fetch: Download = download,
    clock: Clock = system_clock,
    extra: Callable[[Prepared, int, str], list[Signal]] | None = None,
    coarse: bool = False,
    positioning: bool = False,
) -> list[Signal]:
    """Signals of the active setups on the newest FINISHED hourly candle of ``symbol`` (nothing older than
    the last hour: a missed hour is gone, never traded late). ``extra``: the setup lab's passed rules.
    ``coarse`` (a passed rule trades 4h candles): enough hours for 4h candles, and when a 4h candle has just
    closed, ``extra`` also sees it (each detector only fires on candles of its own length)."""
    if not active and extra is None:
        return []
    now = clock()
    hour = now.replace(minute=0, second=0, microsecond=0)
    back = 4 * (WARMUP + 50) if coarse else WARMUP + 50
    hourly = fetch_bars(symbol, "1h", hour - timedelta(hours=back), hour, fetch=fetch)
    daily_end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily = fetch_bars(
        symbol, "1d", daily_end - timedelta(days=cfg.regime_sma_days + 30), daily_end, fetch=fetch
    )
    if not hourly or hourly[-1].t != hour - STEP["1h"]:
        return []  # the last hour is not there (yet): no signal from an older candle
    prep = prepare(hourly, daily, cfg.regime_sma_days)
    if (
        positioning and extra is not None
    ):  # a passed lab rule reads funding/OI: the same values as its backtest
        try:
            prep = with_positioning(prep, symbol, hour, fetch=fetch)
        except TradingError:
            pass  # positioning unknown → only its rules stay silent this hour, every other setup still scans
    last = len(hourly) - 1
    signals = detect(prep, last, symbol, cfg.rr, tuple(sorted(active))) + (
        extra(prep, last, symbol) if extra is not None else []
    )
    if coarse and extra is not None and hour.hour % 4 == 0:
        four = coarser(prep, 4)
        if four.bars and four.bars[-1].t + four.step == hour:  # the 4h candle that has just closed, only
            signals += extra(four, len(four.bars) - 1, symbol)
    return signals


def signal_close(signal: Signal, step: timedelta) -> datetime:
    """When the signal candle closed: ``bar_open`` is the open of its last hour (1h/4h) or the candle's own
    open (15/30 min) — see ``setup_lab.Detector``."""
    return signal.bar_open + min(step, STEP["1h"])


def scan_fine(
    symbol: str,
    cfg: PlaybookConfig,
    extra: Callable[[Prepared, int, str], list[Signal]],
    *,
    fetch: Download = download,
    clock: Clock = system_clock,
    thirty: bool = False,
    positioning: bool = False,
    higher: dict[str, Prepared] | None = None,
) -> list[Signal]:
    """Noah 22.11. („ab 15 min“): the setup lab's passed 15/30-minute rules on the newest FINISHED 15-minute
    candle (nothing older: a missed quarter is gone). ``thirty``: also the 30-minute candle when one has just
    closed. ``higher``: filled with this market's 4h candles (from hourly ones) for rules reading ``h4_…``."""
    now = clock()
    quarter = _floor(now, STEP["15m"])
    back = 2 * (WARMUP + 50) + 2
    bars = fetch_bars(symbol, "15m", quarter - STEP["15m"] * back, quarter, fetch=fetch)
    daily_end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    daily = fetch_bars(
        symbol, "1d", daily_end - timedelta(days=cfg.regime_sma_days + 30), daily_end, fetch=fetch
    )
    if not bars or bars[-1].t != quarter - STEP["15m"]:
        return []  # the last quarter is not there (yet)
    prep = prepare(bars, daily, cfg.regime_sma_days, STEP["15m"])
    if positioning:
        try:
            prep = with_positioning(prep, symbol, quarter, fetch=fetch)
        except TradingError:
            pass  # positioning unknown → only its rules stay silent
    if higher is not None:
        hour = now.replace(minute=0, second=0, microsecond=0)
        hourly = fetch_bars(symbol, "1h", hour - timedelta(hours=4 * (WARMUP + 50)), hour, fetch=fetch)
        higher[symbol] = coarser(prepare(hourly, daily, cfg.regime_sma_days), 4)
    signals = extra(prep, len(prep.bars) - 1, symbol)
    if thirty and quarter.minute % 30 == 0:
        two = coarser(prep, 2)
        if two.bars and two.bars[-1].t + two.step == quarter:  # the 30-minute candle that has just closed
            signals += extra(two, len(two.bars) - 1, symbol)
    return signals


_SIGNAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS playbook_signals (
    id TEXT PRIMARY KEY, setup TEXT NOT NULL, symbol TEXT NOT NULL, bar_open TEXT NOT NULL,
    entry_ref REAL NOT NULL, stop REAL NOT NULL, target REAL NOT NULL, mode TEXT NOT NULL,
    outcome TEXT NOT NULL, r REAL, trade_id TEXT, note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, resolved_at TEXT);
"""
#: outcome: pending (being booked) · paper (a paper trade was opened) · abgelehnt (the risk gate said no) ·
#: offen (observation, still running) · Ziel / Stop (observation resolved on later candles)


class SignalBook:
    """Every signal the scanner saw, once (``id`` = setup|symbol|candle): the paper trade it became, the
    reason the gate refused it, or — for a setup that has not passed its test — an observation that is
    resolved later on real candles (forward test without a fake trade)."""

    def __init__(self, db: Any, clock: Clock = system_clock) -> None:
        self._db = db
        self._clock = clock
        db.script(_SIGNAL_SCHEMA)

    @staticmethod
    def key(signal: Signal) -> str:
        return f"{signal.setup}|{signal.symbol}|{to_wire(signal.bar_open)}"

    def claim(self, signal: Signal, mode: str, allowed: Callable[[], bool] = lambda: True) -> bool:
        """Record the signal before anything is done with it. False = seen before (never booked twice —
        a crash after the claim leaves it ``pending``, never a second trade)."""
        with self._db.transaction() as conn:
            if not allowed():  # inside the write: "Ace stopp" while waiting for the database counts
                return False
            cur = conn.execute(
                "INSERT OR IGNORE INTO playbook_signals (id, setup, symbol, bar_open, entry_ref, stop,"
                " target, mode, outcome, note, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    self.key(signal),
                    signal.setup,
                    signal.symbol,
                    to_wire(signal.bar_open),
                    signal.entry_ref,
                    signal.stop,
                    signal.target,
                    mode,
                    "pending" if mode == "paper" else "offen",
                    signal.reason[:200],
                    to_wire(self._clock()),
                ),
            )
            return cur.rowcount == 1

    def settle(
        self,
        signal: Signal,
        outcome: str,
        *,
        trade_id: str | None = None,
        note: str = "",
        allowed: Callable[[], bool] = lambda: True,
    ) -> None:
        """After "Ace stopp" nothing is written: the claim stays ``pending`` (never booked a second time)."""
        with self._db.transaction() as conn:
            if not allowed():
                return
            conn.execute(
                "UPDATE playbook_signals SET outcome=?, trade_id=?, note=CASE WHEN ?='' THEN note ELSE ? END,"
                " resolved_at=? WHERE id=?",
                (outcome, trade_id, note, note[:300], to_wire(self._clock()), self.key(signal)),
            )

    def recent(self, limit: int = 8) -> list[Any]:
        return self._db.query("SELECT * FROM playbook_signals ORDER BY bar_open DESC LIMIT ?", (limit,))

    def resolve(
        self,
        c: Costs,
        min_rr: float,
        *,
        fetch: Download = download,
        max_days: int = 30,
        allowed: Callable[[], bool] = lambda: True,
        steps: dict[str, timedelta] | None = None,
        max_hold: timedelta | None = None,
    ) -> int:
        """Resolve open observations on the finished hourly candles after their signal, exactly like the
        backtest (limit entry for one candle of the signal's length — ``steps`` per setup, default 1h —, the
        gate's entry check, stop before target). An entry the gate
        would have refused → ``verworfen`` (not counted). Older than ``max_days`` unresolved → ``abgelaufen``.
        "Ace stopp" (``allowed``) is checked before every write. Returns how many were resolved."""
        rows = self._db.query("SELECT * FROM playbook_signals WHERE outcome='offen' ORDER BY bar_open")
        clock = self._clock()
        done = 0
        for row in rows:
            if not allowed():
                break
            step = (steps or {}).get(row["setup"], STEP["1h"])
            interval = "15m" if step < STEP["1h"] else "1h"
            now = _floor(clock, STEP[interval])
            start = from_wire(row["bar_open"]) + min(step, STEP["1h"])  # the signal candle's close
            if now - start > timedelta(days=max_days):
                done += self._finish(row["id"], "abgelaufen", None, allowed)
                continue
            if now <= start:
                continue
            try:
                bars = fetch_bars(row["symbol"], interval, start, now, fetch=fetch)
            except TradingError:
                continue  # no complete candles now: try again next round, never guess
            if not bars:
                continue
            # the limit lives one candle of the signal's own length (a 4h lab rule: four hours), and after a
            # resting fill the target counts only once that candle has ended — as in ``simulate`` (Codex r1)
            hours = max(1, step // STEP[interval])
            stop, target, limit = row["stop"], row["target"], row["entry_ref"]
            resting = bars[0].o >= limit
            entry, fee_in = (limit, c.maker) if resting else (bars[0].o * (1 + c.slip), c.taker)
            if not entry_ok(entry, stop, target, fee_in, c, min_rr):
                done += self._finish(row["id"], "verworfen", None, allowed)
                continue
            first = (
                0
                if not resting
                else next((k for k in range(min(hours, len(bars))) if bars[k].l < limit), None)
            )
            if first is None:
                if len(bars) >= hours:  # the whole candle passed without a dip below the limit
                    done += self._finish(row["id"], "nicht gefüllt", None, allowed)
                continue
            for k in range(first, len(bars)):
                bar = bars[k]
                hit = fill_exit(bar, stop, target, c, target_ok=not resting or k >= hours)
                if hit is None and max_hold is not None and bar.t + STEP[interval] - start >= max_hold:
                    hit = bar.c * (1 - c.slip), c.taker, "Zeit"
                if hit is not None:
                    exit_price, fee_out, reason = hit
                    r = r_multiple(entry, stop, exit_price, fee_in, fee_out, c)
                    done += self._finish(row["id"], reason, r, allowed)
                    break
        return done

    def _finish(
        self, signal_id: str, outcome: str, r: float | None, allowed: Callable[[], bool] = lambda: True
    ) -> int:
        with self._db.transaction() as conn:
            if not allowed():
                return 0
            conn.execute(
                "UPDATE playbook_signals SET outcome=?, r=?, resolved_at=? WHERE id=? AND outcome='offen'",
                (outcome, r, to_wire(self._clock()), signal_id),
            )
        return 1

    def forward(self) -> dict[str, dict[str, Any]]:
        """Per setup: resolved observations (n, total R, profit factor) — the forward test."""
        out: dict[str, dict[str, Any]] = {}
        for setup in SETUPS:
            rs = [
                float(r["r"])
                for r in self._db.query(
                    "SELECT r FROM playbook_signals WHERE setup=? AND outcome IN ('Ziel','Stop','Zeit')"
                    " AND r IS NOT NULL",
                    (setup,),
                )
            ]
            wins, losses = sum(x for x in rs if x > 0), -sum(x for x in rs if x <= 0)
            out[setup] = {
                "n": len(rs),
                "total_r": sum(rs),
                "profit_factor": wins / losses if losses > 0 else None,
                "no_losses": bool(rs) and losses == 0,
            }
        return out


def price(value: float, symbol: str) -> Decimal:
    """Stops and targets as exchange prices (the market's Binance tick), rounded towards the safe side
    (down for both: a slightly larger risk is counted, a slightly smaller target is aimed at)."""
    tick = TICKS.get(symbol)
    if tick is None:
        raise TradingError(f"{symbol} gibt es hier nicht.")
    return Decimal(repr(value)).quantize(tick, rounding=ROUND_DOWN)


def session_open(trading: TradingConfig, now: datetime) -> bool:
    if trading.session is None:
        return True
    local: time = now.astimezone(BERLIN).time()
    return trading.session[0] <= local < trading.session[1]
