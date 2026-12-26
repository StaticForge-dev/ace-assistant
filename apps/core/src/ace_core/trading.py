"""Trading stage 1 — paper (M6g, PLAN §14): Noah's rules in code, simulated fills on live prices, a journal.

* **Market data** from public endpoints, no account, no key: Binance spot price (primary) and Bybit spot
  price as a cross-check (more than ``MAX_SPREAD_PCT`` apart → no fill, "unklar"); funding + open interest
  from Bybit linear perpetuals (context only). Every quote keeps its source URL (provenance).
* **Risk gate** (``config/trading.yaml``, protected): only allowlisted symbols, spot = long only, a stop is
  mandatory and on the right side, reward/risk ≥ ``min_rr``, max trades per day, daily loss stop, Noah's
  session hours, his news rule (no new position around high-impact releases), no averaging down, a
  cool-down after a loss (no revenge trade). The position SIZE is computed — 1 % of equity at risk — never
  chosen.
* **Paper engine:** a market fill at the live price (+ fee), stops and targets checked against the 1-minute
  candles since the last look (a stop and a target in the same minute count as the stop — worst case),
  everything in the journal with the reason.
* **Live orders do not exist here.** ``live_order`` refuses unless Noah set ``live_enabled`` himself, the
  stage is ``live`` AND the stage-3 criteria from his paper journal are met — and even then the live path is
  not built yet (PLAN: exchange chosen only then, MiCA/BaFin). Ace never writes ``trading.yaml``.
* **Journal import:** Noah's Trade-Desk JSON export (his manual journal) → the stage-3 progress
  (≥ 100 trades, ≥ 90 % rule adherence, profit factor > 1.5, max drawdown < 12 %).
"""

from __future__ import annotations

import json
import math
import re
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from ace_kernel.clock import Clock, from_wire, system_clock, to_wire
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitchActive
from loguru import logger

from .official import Download, SourceError, download

BERLIN = ZoneInfo("Europe/Berlin")
BINANCE_PRICE = "https://data-api.binance.vision/api/v3/ticker/price?symbol={symbol}"
BINANCE_KLINES = (
    "https://data-api.binance.vision/api/v3/klines?symbol={symbol}&interval={interval}&startTime={start}"
    "&limit={limit}"
)
BYBIT_SPOT = "https://api.bybit.com/v5/market/tickers?category=spot&symbol={symbol}"
BYBIT_PERP = "https://api.bybit.com/v5/market/tickers?category=linear&symbol={symbol}"
SYMBOLS = {
    "BTC/USDT": "BTCUSDT",
    "ETH/USDT": "ETHUSDT",
    "SOL/USDT": "SOLUSDT",
    "BNB/USDT": "BNBUSDT",
    "XRP/USDT": "XRPUSDT",
    "DOGE/USDT": "DOGEUSDT",
    "ADA/USDT": "ADAUSDT",
    "AVAX/USDT": "AVAXUSDT",
    "LINK/USDT": "LINKUSDT",
    "LTC/USDT": "LTCUSDT",
    "NEAR/USDT": "NEARUSDT",
    "UNI/USDT": "UNIUSDT",
    "TRX/USDT": "TRXUSDT",
    "SUI/USDT": "SUIUSDT",
    "INJ/USDT": "INJUSDT",
    "AAVE/USDT": "AAVEUSDT",
    "ARB/USDT": "ARBUSDT",
    "QNT/USDT": "QNTUSDT",
    "WLD/USDT": "WLDUSDT",
    "ENA/USDT": "ENAUSDT",
    "ZRO/USDT": "ZROUSDT",
    "XLM/USDT": "XLMUSDT",
    "HBAR/USDT": "HBARUSDT",
    "BCH/USDT": "BCHUSDT",
    "ICP/USDT": "ICPUSDT",
    "FIL/USDT": "FILUSDT",
    "RENDER/USDT": "RENDERUSDT",
    "DOT/USDT": "DOTUSDT",
    "TIA/USDT": "TIAUSDT",
    "APT/USDT": "APTUSDT",
    "SEI/USDT": "SEIUSDT",
    "ATOM/USDT": "ATOMUSDT",
    "STRK/USDT": "STRKUSDT",
    "CAKE/USDT": "CAKEUSDT",
    "POL/USDT": "POLUSDT",
    "ALGO/USDT": "ALGOUSDT",
    "ETHFI/USDT": "ETHFIUSDT",
    "SAND/USDT": "SANDUSDT",
    "OP/USDT": "OPUSDT",
    "PYTH/USDT": "PYTHUSDT",
    "ORDI/USDT": "ORDIUSDT",
    "CRV/USDT": "CRVUSDT",
    "GALA/USDT": "GALAUSDT",
    "RUNE/USDT": "RUNEUSDT",
    "LDO/USDT": "LDOUSDT",
    "TRUMP/USDT": "TRUMPUSDT",
    "WLFI/USDT": "WLFIUSDT",
    "HYPE/USDT": "HYPEUSDT",
    "XAUT/USDT": "XAUTUSDT",
    "ONDO/USDT": "ONDOUSDT",
    "PENGU/USDT": "PENGUUSDT",
    "ASTER/USDT": "ASTERUSDT",
    "MMT/USDT": "MMTUSDT",
    "SAHARA/USDT": "SAHARAUSDT",
}
TICKS = {
    "BTC/USDT": Decimal("0.01"),
    "ETH/USDT": Decimal("0.01"),
    "SOL/USDT": Decimal("0.01"),
    "BNB/USDT": Decimal("0.01"),
    "XRP/USDT": Decimal("0.0001"),
    "DOGE/USDT": Decimal("0.00001"),
    "ADA/USDT": Decimal("0.0001"),
    "AVAX/USDT": Decimal("0.001"),
    "LINK/USDT": Decimal("0.001"),
    "LTC/USDT": Decimal("0.01"),
    "NEAR/USDT": Decimal("0.001"),
    "UNI/USDT": Decimal("0.001"),
    "TRX/USDT": Decimal("0.0001"),
    "SUI/USDT": Decimal("0.0001"),
    "INJ/USDT": Decimal("0.001"),
    "AAVE/USDT": Decimal("0.01"),
    "ARB/USDT": Decimal("0.0001"),
    "QNT/USDT": Decimal("0.01"),
    "WLD/USDT": Decimal("0.0001"),
    "ENA/USDT": Decimal("0.0001"),
    "ZRO/USDT": Decimal("0.001"),
    "XLM/USDT": Decimal("0.0001"),
    "HBAR/USDT": Decimal("0.00001"),
    "BCH/USDT": Decimal("0.1"),
    "ICP/USDT": Decimal("0.001"),
    "FIL/USDT": Decimal("0.0001"),
    "RENDER/USDT": Decimal("0.001"),
    "DOT/USDT": Decimal("0.001"),
    "TIA/USDT": Decimal("0.0001"),
    "APT/USDT": Decimal("0.0001"),
    "SEI/USDT": Decimal("0.00001"),
    "ATOM/USDT": Decimal("0.001"),
    "STRK/USDT": Decimal("0.00001"),
    "CAKE/USDT": Decimal("0.001"),
    "POL/USDT": Decimal("0.00001"),
    "ALGO/USDT": Decimal("0.0001"),
    "ETHFI/USDT": Decimal("0.0001"),
    "SAND/USDT": Decimal("0.00001"),
    "OP/USDT": Decimal("0.0001"),
    "PYTH/USDT": Decimal("0.00001"),
    "ORDI/USDT": Decimal("0.001"),
    "CRV/USDT": Decimal("0.0001"),
    "GALA/USDT": Decimal("0.000001"),
    "RUNE/USDT": Decimal("0.001"),
    "LDO/USDT": Decimal("0.0001"),
    "TRUMP/USDT": Decimal("0.001"),
    "WLFI/USDT": Decimal("0.0001"),
    "HYPE/USDT": Decimal("0.01"),
    "XAUT/USDT": Decimal("0.01"),
    "ONDO/USDT": Decimal("0.0001"),
    "PENGU/USDT": Decimal("0.000001"),
    "ASTER/USDT": Decimal("0.0001"),
    "MMT/USDT": Decimal("0.0001"),
    "SAHARA/USDT": Decimal("0.00001"),
}
MARKET_NAMES = {
    **{s.split("/")[0]: s for s in SYMBOLS},
    **{s: s for s in SYMBOLS},
    "BITCOIN": "BTC/USDT",
    "ETHEREUM": "ETH/USDT",
    "ETHER": "ETH/USDT",
    "SOLANA": "SOL/USDT",
    "BINANCE COIN": "BNB/USDT",
    "RIPPLE": "XRP/USDT",
    "DOGECOIN": "DOGE/USDT",
    "DOGE COIN": "DOGE/USDT",
    "CARDANO": "ADA/USDT",
    "AVALANCHE": "AVAX/USDT",
    "CHAINLINK": "LINK/USDT",
    "LITECOIN": "LTC/USDT",
    "NEAR PROTOCOL": "NEAR/USDT",
    "UNISWAP": "UNI/USDT",
    "TRON": "TRX/USDT",
    "INJECTIVE": "INJ/USDT",
    "ARBITRUM": "ARB/USDT",
    "QUANT": "QNT/USDT",
}
MAX_SPREAD_PCT = Decimal("0.5")
MIN_SIZE_SHARE = Decimal("0.25")
MAX_CANDLES = 1000
_PLAIN_DECIMAL = re.compile(r"-?[0-9]{1,20}(?:\.[0-9]{1,20})?")  # same shape the T−60 sentence accepts
MAX_PAGES = 60  # one look walks at most 60 × 1000 candles (~6 weeks of minutes)
_TRADING_LOCK = threading.RLock()  # watch, manual close and new entries never decide at once (Codex M6g)
LIVE_CRITERIA = {"trades": 100, "rule_adherence_pct": 90, "profit_factor": 1.5, "max_drawdown_pct": 12}
NOT_FOR_LIVE = ("ace:arena",)
MAX_IMPORT = 20_000
ARENA_WALK_TTL = timedelta(seconds=60)
QUOTE_MAX_AGE = timedelta(seconds=20)  # a quote older than this at the booking is not „now“ (37.05)
_FINISHED = frozenset({"closed", "geschlossen", "done", "finished", "win", "loss", "be"})


def _journal_counts(row: Any) -> bool:
    """A journal row is stage-3 evidence only when complete: a real moment, an asset, long/short, entry and
    stop above zero and apart, a finite R (Codex 37.10 — 100 bare ``resultR`` objects proved nothing)."""
    try:
        datetime.fromisoformat(str(row["datetime"]).replace("Z", "+00:00"))
        entry, stop, result = Decimal(row["entry"]), Decimal(row["stop"]), Decimal(row["result_r"])
    except (TypeError, ValueError, ArithmeticError):
        return False
    return (
        bool(str(row["asset"]).strip())
        and str(row["direction"]).strip().lower() in ("long", "short")
        and entry > 0
        and stop > 0
        and entry != stop
        and result.is_finite()
    )


def _open_first(trades: list[PaperTrade]) -> list[PaperTrade]:
    """Running trades are walked before waiting orders: their losses are booked before a waiting entry
    checks the account limits at its fill (Codex 37.04)."""
    return sorted(trades, key=lambda t: t.state == "pending")


def _moment(text: str) -> datetime:
    """A journal time as a real moment for the equity order: Noah's export has no zone → Berlin."""
    when = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=BERLIN)


_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_trades (
    id TEXT PRIMARY KEY, symbol TEXT NOT NULL, side TEXT NOT NULL, qty TEXT NOT NULL, entry TEXT NOT NULL,
    stop TEXT NOT NULL, target TEXT, risk TEXT NOT NULL, fee TEXT NOT NULL, opened_at TEXT NOT NULL,
    checked_until TEXT NOT NULL, closed_at TEXT, exit TEXT, exit_reason TEXT, pnl TEXT, result_r TEXT,
    state TEXT NOT NULL, source TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', quotes TEXT NOT NULL,
    announced INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS paper_topups (at TEXT NOT NULL, amount TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS journal_import (
    id TEXT PRIMARY KEY, datetime TEXT NOT NULL, asset TEXT NOT NULL, direction TEXT NOT NULL,
    setup TEXT NOT NULL, entry TEXT, stop TEXT, tp TEXT, result_r TEXT, rule_held INTEGER,
    lesson TEXT NOT NULL, imported_at TEXT NOT NULL);
"""


def berlin_day(now: datetime) -> tuple[datetime, datetime]:
    """Noah's trading day [Berlin midnight, next Berlin midnight) in UTC. Both ends are built in Berlin:
    "start + 24 h" missed the last hour of the 25-hour autumn day, so trades and losses booked then escaped
    the daily limits (Codex review 2026-10-12)."""
    day = now.astimezone(BERLIN).date()
    start = datetime.combine(day, time(0), BERLIN).astimezone(UTC)
    end = datetime.combine(day + timedelta(days=1), time(0), BERLIN).astimezone(UTC)
    return start, end


class TradingError(RuntimeError):
    """German, goes to Noah as is."""


class TradingRefused(TradingError):
    """The risk gate or the live block said no — the reasons are the message."""


# --- config ---------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ArenaLimits:
    """Noah 18.12. („Arena richtig abfeuern, 50–100 Trades am Tag, Konto verbrannt = neue 70.000“): the PAPER
    arena's own gate — no daily-loss stop, no pause after a loss, no news block, no risk tiers; many small
    positions at once. Real money never reads this (stage 3 + Noah's flag stay as they were)."""

    risk_pct: Decimal = Decimal(1)
    max_position_pct: Decimal = Decimal(6)  # a small share per position: ~15 at once, so 50–100 trades fit
    max_trades_per_day: int = 300
    refill_below_pct: Decimal = Decimal(15)  # equity below this share of the start → a fresh start balance
    picks: int = 10  # new trades per look, at most
    min_stop_pct: Decimal = Decimal(0)


@dataclass(frozen=True)
class TradingConfig:
    stage: str = "paper"
    live_enabled: bool = False
    paper_start: Decimal = Decimal("10000")
    risk_pct: Decimal = Decimal("1")
    max_position_pct: Decimal = Decimal(100)
    daily_loss_pct: Decimal = Decimal("3")
    max_trades_per_day: int = 3
    min_rr: Decimal = Decimal("1.5")
    cooldown_after_loss: timedelta = timedelta(minutes=30)
    fee_pct: Decimal = Decimal("0.1")
    maker_fee_pct: Decimal = Decimal("0.1")
    max_hold: timedelta | None = None
    slippage_pct: Decimal = Decimal(0)
    allowlist: tuple[str, ...] = ("BTC/USDT", "ETH/USDT")
    arena_extra: tuple[str, ...] = ()
    spot_only: bool = True
    session: tuple[time, time] | None = (time(10, 0), time(19, 0))
    proposals: tuple[str, ...] = field(default_factory=tuple)
    arena: ArenaLimits | None = None  # trading.yaml ``arena:`` — read only by the paper arena's own config
    tiers: bool = True  # False: the arena's fixed risk, no tiers and no 3 × risk daily stop
    min_stop_pct: Decimal = Decimal(
        0
    )  # the arena desk only (ArenaLimits.min_stop_pct): least stop distance in %


def _dec(value: Any, name: str, low: Decimal, high: Decimal) -> Decimal:
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"trading.yaml: {name} ist keine Zahl") from None
    if not number.is_finite() or not low <= number <= high:
        raise ValueError(f"trading.yaml: {name} außerhalb {low}–{high}")
    return number


def _hold(value: Any) -> timedelta | None:
    """The time stop in whole hours, a multiple of 4 (Codex 22.11.: every candle length — 15 min to 4 h —
    must end exactly on it, in the backtest and in the observations alike); missing = none."""
    if value is None:
        return None
    hours = _dec(value, "max_hold_hours", Decimal(4), Decimal(48))
    if hours % 4:
        raise ValueError("trading.yaml: max_hold_hours muss ein Vielfaches von 4 sein")
    return timedelta(hours=int(hours))


def _arena_limits(block: Any) -> ArenaLimits | None:
    if block is None:
        return None
    if not isinstance(block, dict):
        raise ValueError("trading.yaml: arena muss ein Abschnitt sein")
    trades = block.get("max_trades_per_day", 300)
    picks = block.get("picks", 10)
    if not isinstance(trades, int) or isinstance(trades, bool) or not 1 <= trades <= 1000:
        raise ValueError("trading.yaml: arena.max_trades_per_day 1–1000")
    if not isinstance(picks, int) or isinstance(picks, bool) or not 1 <= picks <= 20:
        raise ValueError("trading.yaml: arena.picks 1–20")
    return ArenaLimits(
        risk_pct=_dec(block.get("per_trade_pct", 1), "arena.per_trade_pct", Decimal("0.1"), Decimal(5)),
        max_position_pct=_dec(
            block.get("max_position_pct", 6), "arena.max_position_pct", Decimal(1), Decimal(100)
        ),
        max_trades_per_day=trades,
        refill_below_pct=_dec(
            block.get("refill_below_pct", 15), "arena.refill_below_pct", Decimal(0), Decimal(90)
        ),
        picks=picks,
        min_stop_pct=_dec(block.get("min_stop_pct", 0), "arena.min_stop_pct", Decimal(0), Decimal(10)),
    )


def load_trading_config(path: Path) -> TradingConfig:
    """Protected file; missing → None-like default is NOT used: a broken or missing file stops trading."""
    data = yaml.safe_load(path.read_text("utf-8"))
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("trading.yaml: version: 1 fehlt")
    stage = data.get("stage")
    if stage not in ("paper", "shadow", "live"):
        raise ValueError("trading.yaml: stage muss paper | shadow | live sein")
    live = data.get("live_enabled")
    if not isinstance(live, bool):
        raise ValueError("trading.yaml: live_enabled muss true/false sein")
    risk = data.get("risk") or {}
    allow = tuple(str(s) for s in data.get("allowlist") or [])
    if not allow or any(s not in SYMBOLS for s in allow):
        raise ValueError(f"trading.yaml: allowlist nur aus {sorted(SYMBOLS)}")
    extra = tuple(str(s) for s in data.get("arena_extra") or [])
    if any(s not in SYMBOLS or s in allow for s in extra):
        raise ValueError("trading.yaml: arena_extra nur aus bekannten Märkten, nicht schon in allowlist")
    session = data.get("session")
    window = None
    if session is not None:
        window = (time.fromisoformat(str(session["start"])), time.fromisoformat(str(session["end"])))
    trades = risk.get("max_trades_per_day")
    if not isinstance(trades, int) or isinstance(trades, bool) or not 1 <= trades <= 100:
        raise ValueError("trading.yaml: risk.max_trades_per_day 1–100")
    return TradingConfig(
        arena=_arena_limits(data.get("arena")),
        stage=stage,
        live_enabled=live,
        paper_start=_dec(
            (data.get("paper") or {}).get("start_usdt", 10000),
            "paper.start_usdt",
            Decimal(100),
            Decimal(10**7),
        ),
        risk_pct=_dec(risk.get("per_trade_pct"), "risk.per_trade_pct", Decimal("0.1"), Decimal(2)),
        max_position_pct=_dec(
            risk.get("max_position_pct", 100), "risk.max_position_pct", Decimal(5), Decimal(100)
        ),
        daily_loss_pct=_dec(risk.get("daily_loss_pct"), "risk.daily_loss_pct", Decimal("0.5"), Decimal(10)),
        max_trades_per_day=trades,
        min_rr=_dec(risk.get("min_rr", "1.5"), "risk.min_rr", Decimal(0), Decimal(10)),
        cooldown_after_loss=timedelta(
            minutes=int(_dec(risk.get("cooldown_after_loss_min", 30), "cooldown", Decimal(0), Decimal(1440)))
        ),
        fee_pct=(taker := _dec(data.get("fee_pct", "0.1"), "fee_pct", Decimal(0), Decimal(1))),
        # a maker fee above the taker fee is a typo, never a venue
        maker_fee_pct=_dec(data.get("maker_fee_pct", taker), "maker_fee_pct", Decimal(0), taker),
        max_hold=_hold(data.get("max_hold_hours")),
        slippage_pct=_dec(
            (data.get("playbook") or {}).get("slippage_pct", 0),
            "playbook.slippage_pct",
            Decimal(0),
            Decimal(1),
        ),
        allowlist=allow,
        arena_extra=extra,
        spot_only=data.get("spot_only") is not False,
        session=window,
        proposals=tuple(str(p) for p in data.get("proposals") or []),
    )


# --- market data ----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Quote:
    symbol: str
    price: Decimal
    at: datetime
    sources: tuple[str, ...]  # the URLs the price came from


def _price(body: bytes, path: tuple[str | int, ...]) -> Decimal:
    data: Any = json.loads(body.decode("utf-8"))
    for key in path:
        data = data[key]
    value = Decimal(str(data))
    if not value.is_finite() or value <= 0:
        raise ValueError("kein Preis")
    return value


FEAR_GREED = "https://api.alternative.me/fng/?limit=1&format=json"


OKX_LIQUIDATIONS = (
    "https://www.okx.com/api/v5/public/liquidation-orders?instType=SWAP&uly=BTC-USDT&state=filled"
)
OKX_BTC_CONTRACT = Decimal("0.01")
LIQUIDATION_WINDOW = timedelta(hours=1)


class Market:
    """Public prices; ``fetch(url, timeout_s=…) -> bytes`` is injectable for tests."""

    def __init__(self, fetch: Download = download, clock: Clock = system_clock) -> None:
        self._fetch = fetch
        self._clock = clock

    def quote(self, symbol: str) -> Quote:
        code = SYMBOLS.get(symbol)
        if code is None:
            raise TradingError(f"{symbol} gibt es hier nicht.")
        a, b = BINANCE_PRICE.format(symbol=code), BYBIT_SPOT.format(symbol=code)
        try:
            binance = _price(self._fetch(a, timeout_s=8.0), ("price",))
            bybit = _price(self._fetch(b, timeout_s=8.0), ("result", "list", 0, "lastPrice"))
        except (
            SourceError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            UnicodeDecodeError,
            InvalidOperation,
        ):
            raise TradingError("Kurs gerade nicht verfügbar (Binance/Bybit).") from None
        if abs(binance - bybit) / binance * 100 > MAX_SPREAD_PCT:
            raise TradingError("Binance und Bybit weichen zu weit ab — Kurs unklar, kein Fill.")
        return Quote(symbol, binance, self._clock(), (a, b))

    def context(self, symbol: str) -> dict[str, str]:
        """Funding + open interest (Bybit perpetual) — context for the journal, never a trading input.
        Only raw API strings that are plain ASCII decimals pass (``Decimal`` would quietly accept
        ``0.00_01``, whitespace or fullwidth digits); any other field is dropped, never repaired."""
        code = SYMBOLS.get(symbol)
        if code is None:
            return {}
        try:
            row = json.loads(self._fetch(BYBIT_PERP.format(symbol=code), timeout_s=8.0))["result"]["list"][0]
            raw = {"funding": row["fundingRate"], "oi_usd": row["openInterestValue"]}
        except (SourceError, ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError):
            return {}
        return {k: v for k, v in raw.items() if isinstance(v, str) and _PLAIN_DECIMAL.fullmatch(v)}

    def sentiment(self) -> dict[str, str]:
        """Crypto Fear & Greed (alternative.me, public, no key) — PLAN §14 T−60 „Sentiment“. Only a whole
        number 0–100 passes; anything else → {} (never a guessed mood)."""
        try:
            row = json.loads(self._fetch(FEAR_GREED, timeout_s=8.0))["data"][0]
            value = row["value"]
        except (SourceError, ValueError, KeyError, IndexError, TypeError, UnicodeDecodeError):
            return {}
        if (
            not isinstance(value, str)
            or not value.isascii()
            or not value.isdigit()
            or not 0 <= int(value) <= 100
        ):
            return {}
        return {"fng": str(int(value))}

    def liquidations(self) -> dict[str, str]:
        """BTC liquidations of the last hour on OKX — PLAN §14 T−60 „Liquidationen“. Long and short in
        dollars (contracts × 0.01 BTC × bankruptcy price); ``liq_partial`` = OKX's page was full inside the
        hour, so the sums are a lower bound. Any malformed entry → {} (never a half-read number)."""
        try:
            details = json.loads(self._fetch(OKX_LIQUIDATIONS, timeout_s=8.0))["data"][0]["details"]
            if not isinstance(details, list):
                return {}
            now = self._clock()
            since = now - LIQUIDATION_WINDOW
            sums = {"long": Decimal(0), "short": Decimal(0)}
            reached_back = False  # the page goes back past the hour → the sums are complete
            for item in details:
                side, size, price, stamp = item["posSide"], item["sz"], item["bkPx"], item["ts"]
                if side not in sums or not all(
                    isinstance(v, str) and _PLAIN_DECIMAL.fullmatch(v) for v in (size, price, stamp)
                ):
                    return {}
                if Decimal(size) <= 0 or Decimal(price) <= 0:
                    return {}
                when = datetime.fromtimestamp(int(stamp) / 1000, UTC)
                if when < since:
                    reached_back = True
                    continue
                if when > now:  # dated in the future (Codex): not this hour, and proves nothing
                    continue
                sums[side] += Decimal(size) * OKX_BTC_CONTRACT * Decimal(price)
        except (
            SourceError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            UnicodeDecodeError,
            InvalidOperation,
            OverflowError,  # an absurd timestamp (Codex): isolated, never breaks the warning
            OSError,
        ):
            return {}
        try:  # rounded down: never more than read; an absurd total (> 28 digits) is no number (Codex)
            whole = {k: v.quantize(Decimal(1), rounding=ROUND_DOWN) for k, v in sums.items()}
        except InvalidOperation:
            return {}
        out = {"liq_long_usd": f"{whole['long']}", "liq_short_usd": f"{whole['short']}"}
        if not reached_back:  # nothing older than the hour on OKX's page: more may have been cut off
            out["liq_partial"] = "1"
        return out

    def candles(
        self, symbol: str, since: datetime, interval: str = "1m"
    ) -> list[tuple[datetime, Decimal, Decimal, Decimal]]:
        """Finished candles (open time, open, high, low) opening at or after ``since`` — ``1m`` or ``1s``."""
        code = SYMBOLS.get(symbol)
        if code is None:
            raise TradingError(f"{symbol} gibt es hier nicht.")
        if interval not in ("1m", "1s"):
            raise TradingError("Kerzen nur 1m oder 1s.")
        step = timedelta(minutes=1) if interval == "1m" else timedelta(seconds=1)
        start = since.replace(microsecond=0) if interval == "1s" else since.replace(second=0, microsecond=0)
        url = BINANCE_KLINES.format(
            symbol=code, interval=interval, start=int(start.timestamp() * 1000), limit=MAX_CANDLES
        )
        try:
            rows = json.loads(self._fetch(url, timeout_s=10.0).decode("utf-8"))
        except (SourceError, ValueError, UnicodeDecodeError):
            raise TradingError("Kerzen gerade nicht verfügbar.") from None
        now = self._clock()
        out = []
        for row in rows if isinstance(rows, list) else []:
            try:
                opened = datetime.fromtimestamp(int(row[0]) / 1000, UTC)
                first, high, low = Decimal(str(row[1])), Decimal(str(row[2])), Decimal(str(row[3]))
                last = Decimal(str(row[4]))
            except (ValueError, TypeError, IndexError, InvalidOperation, OverflowError, OSError):
                raise TradingError("Kerzen fehlerhaft.") from None
            if not (opened >= start and opened + step <= now):
                continue
            # a candle that cannot be real (open outside high/low, ≤ 0, NaN) is refused, never half used:
            # an open above a short's stop with a lower high would miss the stop (Codex 37.08) — the walk
            # then says "unclear" and nobody acts as if nothing happened
            prices = (first, high, low, last)
            if not all(p.is_finite() and p > 0 for p in prices) or not (
                low <= first <= high and low <= last <= high
            ):
                raise TradingError("Kerzen fehlerhaft.")
            out.append((opened, first, high, low))
        return sorted(out)

    def price_at(self, symbol: str, at: datetime) -> Decimal:
        """The price at ``at``: the close of Binance's minute that ends there — like the backtest's candle
        close (Codex 22.11.: the next minute's open is another trade). shortcut: a deadline inside a minute
        takes the minute that ended before it; fills happen on whole minutes, so ``hold_until`` normally is
        one."""
        code = SYMBOLS.get(symbol)
        if code is None:
            raise TradingError(f"{symbol} gibt es hier nicht.")
        start = at.replace(second=0, microsecond=0) - timedelta(minutes=1)
        url = BINANCE_KLINES.format(symbol=code, interval="1m", start=int(start.timestamp() * 1000), limit=1)
        try:
            rows = json.loads(self._fetch(url, timeout_s=10.0).decode("utf-8"))
            row = rows[0]
            price = Decimal(str(row[4]))
            exact = datetime.fromtimestamp(int(row[0]) / 1000, UTC) == start
        except (SourceError, ValueError, UnicodeDecodeError, TypeError, IndexError, KeyError,
                InvalidOperation, OverflowError, OSError):  # fmt: skip
            raise TradingError("Kurs zum Fristende gerade nicht verfügbar.") from None
        finished = start + timedelta(minutes=1) <= self._clock()
        if not exact or not finished or not price.is_finite() or price <= 0:
            raise TradingError("Kurs zum Fristende gerade nicht verfügbar.")
        return price


RISK_TIERS = (
    (150, Decimal("1.8"), Decimal(15), Decimal(5)),
    (50, Decimal("1.5"), Decimal(10), Decimal(2)),
)
MAX_RISK_PCT = Decimal(10)  # hard ceiling, whatever a tier or trading.yaml says
GUARD_RISK_PCT = Decimal(1)  # without a proven record: never more (trading.yaml may only go lower)
DAILY_LOSS_FACTOR = 3  # the daily loss stop grows with the risk: three full losses a day


def risk_tier(pnls: Sequence[Decimal], start: Decimal, base: Decimal) -> Decimal:
    """Risk per trade in % for an account with these closed results (oldest first); ``base``: trading.yaml."""
    wins = sum((p for p in pnls if p > 0), Decimal(0))
    losses = -sum((p for p in pnls if p < 0), Decimal(0))
    pf = wins / losses if losses > 0 else (Decimal("Infinity") if wins > 0 else Decimal(0))
    equity = peak = start
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
    drawdown = (peak - equity) / peak * 100 if peak > 0 else Decimal(100)
    for trades, min_pf, max_dd, pct in RISK_TIERS:
        if len(pnls) >= trades and pf >= min_pf and drawdown < max_dd:
            return min(pct, MAX_RISK_PCT)
    # the guard: trading.yaml may set it lower, never above 1 % (Codex r1: a config never skips the tiers)
    return min(base, GUARD_RISK_PCT)


def tiered(config: TradingConfig, pnls: Sequence[Decimal]) -> TradingConfig:
    """The config the gate uses now: the tier's risk and, on every path, a daily stop of 3 × that risk."""
    if not config.tiers:  # the paper arena: its own fixed limits (ArenaLimits), nothing is tightened
        return config
    risk = risk_tier(pnls, config.paper_start, config.risk_pct)
    return replace(config, risk_pct=risk, daily_loss_pct=risk * DAILY_LOSS_FACTOR)


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str  # long | short
    stop: Decimal
    target: Decimal | None = None


def _fees(config: TradingConfig, limit: bool) -> tuple[Decimal, Decimal, Decimal]:
    """(entry, target exit, stop exit) as fractions: a limit order pays maker, a market order taker."""
    maker, taker = config.maker_fee_pct / 100, config.fee_pct / 100
    return (maker if limit else taker), maker, taker


def risk_check(
    order: Order,
    entry: Decimal,
    *,
    config: TradingConfig,
    equity: Decimal,
    free_cash: Decimal,
    today_trades: int,
    today_pnl: Decimal,
    open_symbols: set[str],
    last_loss_at: datetime | None,
    now: datetime,
    news_block: str | None,
    limit: bool = False,
) -> tuple[list[str], Decimal, Decimal]:
    """(every violated rule in German, position size, risk in USDT). Empty list = the trade may be opened.

    Fees count everywhere (Codex M6g): the risk of one unit is the stop distance PLUS the fee in and the fee
    out at the stop; reward/risk uses the reward after both fees. Spot: the position plus its entry fee must
    fit into the cash that is not already in open trades. Noah 22.11.: ``limit`` = the entry is a limit
    order (maker fee); the target always rests as a limit order (maker), the stop is a market order
    (taker)."""
    why: list[str] = []
    prices = (entry, order.stop) if order.target is None else (entry, order.stop, order.target)
    if not all(isinstance(p, Decimal) and p.is_finite() and p > 0 for p in prices):
        # a lab stop below zero or an arena stop rounded to 0 never reaches a division (Codex 37.07)
        return ["Einstieg, Stop und Ziel müssen echte Preise über 0 sein."], Decimal(0), Decimal(0)
    fee_in, fee_out, fee_stop = _fees(config, limit)
    if order.symbol not in config.allowlist:
        why.append(f"{order.symbol} steht nicht auf der Liste ({', '.join(config.allowlist)}).")
    if order.side not in ("long", "short"):
        why.append("Richtung bitte long oder short.")
    if config.spot_only and order.side == "short":
        why.append("Spot ohne Hebel: kein Short.")
    direction = Decimal(1) if order.side == "long" else Decimal(-1)
    if order.side == "long" and not order.stop < entry:
        why.append("Stop muss unter dem Einstieg liegen.")
    if order.side == "short" and not order.stop > entry:
        why.append("Stop muss über dem Einstieg liegen.")
    # the stop is a market order: it fills worse by the slippage, so the risk and the R/R count from there
    # (Codex 37.06 — else a 1 % trade loses more than 1 % at its stop)
    stop_fill = order.stop * (1 - direction * config.slippage_pct / 100)
    if abs(entry - order.stop) / entry * 100 < config.min_stop_pct:
        why.append(
            f"Stop zu eng: mindestens {config.min_stop_pct} % Abstand zum Einstieg (Gebühren + Rauschen)."
        )
    risk_per_unit = abs(entry - stop_fill) + fee_in * entry + fee_stop * stop_fill
    if risk_per_unit <= 0:
        return [*why, "Stop-Abstand ist null."], Decimal(0), Decimal(0)
    if order.target is None:
        why.append("Ziel fehlt — Chance/Risiko muss vor dem Einstieg feststehen.")
    else:
        reward = direction * (order.target - entry) - fee_in * entry - fee_out * order.target
        if direction * (order.target - entry) <= 0:
            why.append("Ziel liegt auf der falschen Seite.")
        elif reward / risk_per_unit < config.min_rr:
            why.append(f"Chance/Risiko nach Gebühren {reward / risk_per_unit:.2f} unter {config.min_rr}.")
    if today_trades >= config.max_trades_per_day:
        why.append(f"Heute schon {today_trades} Trades — Maximum {config.max_trades_per_day}.")
    if today_pnl <= -(equity * config.daily_loss_pct / 100):
        why.append(f"Tagesverlust-Stopp ({config.daily_loss_pct} %) erreicht — für heute Schluss.")
    if order.symbol in open_symbols:
        why.append("Auf diesem Markt läuft schon ein Trade — kein Nachkaufen.")
    if last_loss_at is not None and now - last_loss_at < config.cooldown_after_loss:
        minutes = int((config.cooldown_after_loss - (now - last_loss_at)).total_seconds() // 60) + 1
        why.append(f"Pause nach Verlust (kein Revenge-Trade) — noch {minutes} min.")
    if config.session is not None:
        local = now.astimezone(BERLIN).time()
        if not config.session[0] <= local < config.session[1]:
            why.append(f"Außerhalb der Handelszeit {config.session[0]:%H:%M}–{config.session[1]:%H:%M}.")
    if news_block:
        why.append(news_block)
    unit = Decimal("0.00001")
    cost = entry * (1 + fee_in)  # one unit with its entry fee
    # the normal size: risk_pct at risk, but never more than max_position_pct of the account in it
    wanted = min(
        equity * config.risk_pct / 100 / risk_per_unit, equity * config.max_position_pct / 100 / cost
    )
    free = max(free_cash, Decimal(0)) / cost
    # spot: never more than the cash not already in open trades
    size = min(wanted, free).quantize(unit, rounding=ROUND_DOWN)
    if size <= 0:
        why.append("Kein freies Kapital für diesen Trade (Spot, kein Hebel).")
    elif free < wanted * MIN_SIZE_SHARE:
        why.append(
            f"Zu wenig freies Kapital: nur {free / wanted * 100:.0f} % der normalen Größe frei "
            "(Spot, kein Hebel)."
        )
    return why, size, size * risk_per_unit


# --- paper book -----------------------------------------------------------------------------------------
@dataclass(frozen=True)
class PaperTrade:
    id: str
    symbol: str
    side: str
    qty: Decimal
    entry: Decimal
    stop: Decimal
    target: Decimal | None
    risk: Decimal
    opened_at: str
    state: str
    exit: Decimal | None
    exit_reason: str
    pnl: Decimal | None
    result_r: Decimal | None
    closed_at: str | None = None


def _trade(row: Any) -> PaperTrade:
    def d(v: Any) -> Decimal | None:
        return None if v is None else Decimal(v)

    return PaperTrade(
        row["id"],
        row["symbol"],
        row["side"],
        Decimal(row["qty"]),
        Decimal(row["entry"]),
        Decimal(row["stop"]),
        d(row["target"]),
        Decimal(row["risk"]),
        row["opened_at"],
        row["state"],
        d(row["exit"]),
        row["exit_reason"] or "",
        d(row["pnl"]),
        d(row["result_r"]),
        row["closed_at"] if "closed_at" in row.keys() else None,
    )


class PaperDesk:
    def __init__(
        self,
        *,
        db: Database,
        config: Callable[[], TradingConfig],
        market: Market,
        killswitch: Any,
        news_block: Callable[[datetime, datetime], str | None],
        clock: Clock = system_clock,
        walk_ttl: timedelta | None = None,
    ) -> None:
        """``news_block(now, until)``: Noah's news rule for a position that may open from ``now`` until
        ``until`` (a market order: ``until == now``; a waiting limit order: its end — Codex 14.05)."""
        self._lock = _TRADING_LOCK  # one process-wide lock: tool, HUD and watcher may hold different desks
        self._db = db
        db.script(_SCHEMA)
        with self._lock:  # Codex r1: two desks on one file must not both add the column
            columns = {r["name"] for r in db.query("PRAGMA table_info(paper_trades)")}
            if "expires_at" not in columns:
                db.script("ALTER TABLE paper_trades ADD COLUMN expires_at TEXT")
            if "hold_until" not in columns:
                db.script("ALTER TABLE paper_trades ADD COLUMN hold_until TEXT")
        self._config = config
        self._market = market
        self._kill = killswitch
        self._news = news_block
        self._clock = clock
        self._walk_ttl = walk_ttl  # a clear walk this young (since its end) is reused for a PAPER booking
        self._walked: datetime | None = None  # when the last clear ``reconcile_all`` ended
        self.on_fill: Callable[[Any, str, datetime], None] | None = None

    # state -----------------------------------------------------------------------------------------------
    def topped(self, conn: Any = None) -> Decimal:
        """Everything added to the account after the start (arena refills, 18.12.)."""
        rows = (
            conn.execute("SELECT amount FROM paper_topups")
            if conn
            else self._db.query("SELECT amount FROM paper_topups")
        )
        return sum((Decimal(r[0]) for r in rows), Decimal(0))

    def top_up(self, amount: Decimal, reason: str) -> None:
        """Noah 18.12.: „wenn du die 70.000 verbrennst, hol dir nochmal 70.000“ — paper money only."""
        if not amount.is_finite() or amount <= 0:
            raise TradingError("Aufstockung muss größer als 0 sein.")
        with self._lock, self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO paper_topups (at, amount, reason) VALUES (?,?,?)",
                (to_wire(self._clock()), str(amount), reason[:200]),
            )

    def equity(self) -> Decimal:
        config = self._config()
        pnl = sum(
            (Decimal(r["pnl"]) for r in self._db.query("SELECT pnl FROM paper_trades WHERE state='closed'")),
            Decimal(0),
        )
        return config.paper_start + self.topped() + pnl

    def closed_since(self, since: datetime) -> tuple[Decimal, int]:
        """Result + number of paper trades closed since ``since`` (USDT): shown, never counted as money."""
        rows = self._db.query(
            "SELECT pnl FROM paper_trades WHERE state='closed' AND closed_at >= ?", (to_wire(since),)
        )
        return sum((Decimal(r["pnl"]) for r in rows), Decimal(0)), len(rows)

    def open_trades(self) -> list[PaperTrade]:
        return [
            _trade(r)
            for r in self._db.query(
                "SELECT * FROM paper_trades WHERE state IN ('open','pending') ORDER BY opened_at"
            )  # a waiting limit order holds its market, its cash and its place among today's trades
        ]

    def recent(self, limit: int = 20) -> list[PaperTrade]:
        rows = self._db.query("SELECT * FROM paper_trades ORDER BY opened_at DESC LIMIT ?", (limit,))
        return [_trade(r) for r in rows]

    def losses(self, since: datetime, sources: tuple[str, ...], limit: int = 20) -> list[dict[str, Any]]:
        """Noah 22.11. „herausfinden, warum er den Trade verloren hat“: closed losing trades of these sources
        since ``since``, newest first — the facts a post-mortem needs (never Noah's own: not in
        ``sources``)."""
        marks = ",".join("?" * len(sources))
        rows = self._db.query(
            "SELECT id, symbol, side, entry, stop, target, opened_at, closed_at, exit, exit_reason, result_r,"
            f" source, note FROM paper_trades WHERE state='closed' AND source IN ({marks})"
            " AND CAST(pnl AS REAL) < 0 AND closed_at >= ? ORDER BY closed_at DESC LIMIT ?",
            (*sources, to_wire(since), limit),
        )
        return [dict(r) for r in rows]

    def risk_now(self) -> Decimal:
        """The risk per trade the gate uses right now (risk tier from this account's closed trades)."""
        rows = self._db.query("SELECT pnl FROM paper_trades WHERE state='closed' ORDER BY closed_at, id")
        return tiered(self._config(), [Decimal(r["pnl"]) for r in rows]).risk_pct

    def score(self, source: str | None = None) -> dict[str, Any]:
        """Closed paper trades (all, or one ``source``) — the Paper-Arena's leaderboard. ``total_r`` in R,
        ``pnl`` and ``profit_factor`` in MONEY (Codex 37.12: +2 R on small risks and −1 R on big ones is a
        positive R sum and a losing account)."""
        where, args = ("", ()) if source is None else (" AND source=?", (source,))
        rows = self._db.query(f"SELECT result_r, pnl FROM paper_trades WHERE state='closed'{where}", args)
        money = [Decimal(r["pnl"]) for r in rows]
        wins = sum((m for m in money if m > 0), Decimal(0))
        losses = -sum((m for m in money if m < 0), Decimal(0))
        opened = self._db.query(f"SELECT COUNT(*) AS n FROM paper_trades WHERE state='open'{where}", args)
        return {
            "trades": len(rows),
            "open": opened[0]["n"],
            "total_r": sum((Decimal(r["result_r"]) for r in rows), Decimal(0)),
            "pnl": sum(money, Decimal(0)),
            "profit_factor": (wins / losses) if losses > 0 else (None if wins == 0 else Decimal("Infinity")),
        }

    def trades_today(self, now: datetime) -> int:
        """Today's trades as the gate counts them: waiting limit orders too, expired ones never."""
        start, end = self._day_bounds(now)
        return int(
            self._db.query(
                "SELECT COUNT(*) AS n FROM paper_trades WHERE opened_at >= ? AND opened_at < ?"
                " AND state != 'expired'",
                (start, end),
            )[0]["n"]
        )

    def _day_bounds(self, now: datetime) -> tuple[str, str]:
        start, end = berlin_day(now)
        return to_wire(start), to_wire(end)

    # open ------------------------------------------------------------------------------------------------
    def open(self, order: Order, *, source: str = "noah", note: str = "") -> PaperTrade:
        config = self._config()
        if config.stage not in ("paper", "shadow", "live"):
            raise TradingRefused("Trading-Konfiguration ungültig.")
        if order.symbol not in config.allowlist:  # before any network call
            raise TradingRefused(f"{order.symbol} steht nicht auf der Liste ({', '.join(config.allowlist)}).")
        self._kill.ensure_allowed()
        with self._lock:  # stops/targets of open trades are booked BEFORE a new entry is judged
            if not self._walk_for_booking(config):
                raise TradingRefused("Offene Trades nicht prüfbar (Kurse fehlen) — keine neue Position.")
            return self._book(order, config, source, note)

    def place_limit(
        self,
        order: Order,
        limit: Decimal,
        expires: datetime,
        *,
        source: str,
        note: str = "",
        hold: timedelta | None = None,
    ) -> PaperTrade:
        """Noah 22.11.: a limit buy at ``limit`` (the signal candle's close), valid until ``expires`` — it
        fills only when the price trades BELOW it (maker fee), else it expires and nothing happened. Is the
        live price already under it, the order would take liquidity: it fills now at that price as a market
        order (taker) — exactly what the backtest does with a candle opening under the limit. Noah 24.11.: a
        short is the mirror image — a limit sell that fills only when the price trades ABOVE it (the gate
        still refuses shorts while ``spot_only`` is on)."""
        config = self._config()
        if order.side not in ("long", "short"):
            raise TradingRefused("Richtung bitte long oder short.")
        if order.symbol not in config.allowlist:
            raise TradingRefused(f"{order.symbol} steht nicht auf der Liste ({', '.join(config.allowlist)}).")
        if not (limit.is_finite() and limit > 0):
            raise TradingRefused("Limit-Preis ungültig.")
        self._kill.ensure_allowed()
        with self._lock:
            if not self._walk_for_booking(config):
                raise TradingRefused("Offene Trades nicht prüfbar (Kurse fehlen) — keine neue Position.")
            return self._book(order, config, source, note, limit=(limit, expires), hold=hold)

    def _book(
        self,
        order: Order,
        config: TradingConfig,
        source: str,
        note: str,
        limit: tuple[Decimal, datetime] | None = None,
        hold: timedelta | None = None,
    ) -> PaperTrade:
        sign = Decimal(1) if order.side == "long" else Decimal(-1)
        for _ in range(3):
            quote = self._market.quote(order.symbol)
            now = self._clock()
            if limit is not None and now >= limit[1]:
                raise TradingRefused("Limit-Order schon abgelaufen.")
            # a resting bid sits at or under the price, a resting offer (short) at or above; else marketable
            resting = limit is not None and sign * (quote.price - limit[0]) >= 0
            # a limit already through the live price takes liquidity: a market fill, slippage like the
            # backtest's — worse for the side that trades (higher for a buy, lower for a sell)
            entry = (
                limit[0]
                if resting and limit is not None
                else quote.price * (1 + sign * config.slippage_pct / 100)
                if limit is not None
                else quote.price
            )
            # a minute may have finished while the quote was fetched: walk the history again up to the fill
            if not self._walk_for_booking(config, now):
                raise TradingRefused("Offene Trades nicht prüfbar (Kurse fehlen) — keine neue Position.")
            # the walk may have taken long: expiry, news and the booking time count from NOW, never from the
            # quote — else a backdated order could fill on candles before it existed (Codex 37.05)
            now = self._clock()
            if now - quote.at <= QUOTE_MAX_AGE:
                break
        else:
            raise TradingRefused("Kurs ist veraltet (Prüfung dauerte zu lange) — bitte gleich nochmal.")
        if limit is not None and now >= limit[1]:
            raise TradingRefused("Limit-Order schon abgelaufen.")
        start, end = self._day_bounds(now)
        with self._db.transaction() as conn:  # the gate and the booking in one step: no race to "3 trades"
            today = conn.execute(  # an expired limit order never traded: it holds no place
                "SELECT COUNT(*) FROM paper_trades WHERE opened_at >= ? AND opened_at < ?"
                " AND state != 'expired'",
                (start, end),
            ).fetchone()[0]
            pnl = sum(
                (
                    Decimal(r[0])
                    for r in conn.execute(
                        "SELECT pnl FROM paper_trades WHERE state='closed' AND closed_at >= ?"
                        " AND closed_at < ?",
                        (start, end),
                    )
                ),
                Decimal(0),
            )
            open_symbols = {
                r[0]
                for r in conn.execute("SELECT symbol FROM paper_trades WHERE state IN ('open','pending')")
            }
            loss = conn.execute(
                "SELECT closed_at FROM paper_trades WHERE state='closed' AND CAST(pnl AS REAL) < 0"
                " ORDER BY closed_at DESC LIMIT 1"
            ).fetchone()
            pnls = [
                Decimal(r[0])
                for r in conn.execute(
                    "SELECT pnl FROM paper_trades WHERE state='closed' ORDER BY closed_at, id"
                )
            ]
            equity = config.paper_start + self.topped(conn) + sum(pnls, Decimal(0))
            config = tiered(config, pnls)
            committed = sum(
                (
                    Decimal(r[0]) * Decimal(r[1]) + Decimal(r[2])
                    for r in conn.execute(
                        "SELECT qty, entry, fee FROM paper_trades WHERE state IN ('open','pending')"
                    )
                ),
                Decimal(0),
            )
            why, size, risk = risk_check(
                order,
                entry,
                config=config,
                equity=equity,
                free_cash=equity - committed,
                today_trades=today,
                today_pnl=pnl,
                open_symbols=open_symbols,
                last_loss_at=from_wire(loss[0]) if loss else None,
                now=now,
                # Codex 14.05: a resting order fills later without a new check — the rule over its whole life
                news_block=self._news(now, limit[1] if resting and limit is not None else now),
                limit=resting,
            )
            if why:
                raise TradingRefused(" · ".join(why))
            self._kill.ensure_allowed()  # again at the booking: a stop during the quote books nothing
            fee = (size * entry * _fees(config, resting)[0]).quantize(Decimal("0.0001"))
            trade_id = uuid.uuid4().hex[:12]
            # stops/targets are only looked for AFTER the fill: from the next whole second (1-s candles)
            watch_from = now.replace(microsecond=0) + (
                timedelta(seconds=1) if now.microsecond else timedelta()
            )
            conn.execute(
                "INSERT INTO paper_trades (id, symbol, side, qty, entry, stop, target, risk, fee, opened_at,"
                " checked_until, state, source, note, quotes, expires_at, hold_until)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    trade_id,
                    order.symbol,
                    order.side,
                    str(size),
                    str(entry),
                    str(order.stop),
                    None if order.target is None else str(order.target),
                    str(risk),
                    str(fee),
                    to_wire(now),
                    to_wire(watch_from),
                    "pending" if resting else "open",
                    source,
                    note[:300],
                    json.dumps(quote.sources),
                    to_wire(limit[1]) if resting and limit is not None else None,
                    None if hold is None else to_wire(now + hold),  # from the placement = the entry candle
                ),
            )
            return _trade(conn.execute("SELECT * FROM paper_trades WHERE id=?", (trade_id,)).fetchone())

    # watch -----------------------------------------------------------------------------------------------
    def watch(self, allowed: Callable[[], bool] = lambda: True) -> list[PaperTrade]:
        """Close open trades whose stop or target was touched AFTER the fill: inside the entry minute by
        1-second candles, then by finished 1-minute candles. A candle that touched both counts as the stop
        (worst case). Returns the trades closed now."""
        closed: list[PaperTrade] = []
        for trade in _open_first(self.open_trades()):
            if not allowed():
                break
            with self._lock:
                state, result = self._reconcile(trade)
            if state == "closed" and result is not None:
                closed.append(result)
            elif state == "checked":
                if trade.state == "pending":
                    try:  # Codex r2: one order's check never stops the watch of the others
                        if (late := self._news_recheck(trade)) is not None:
                            closed.append(late)  # filled AND closed while the rule was asked: still told
                            continue
                    except Exception as exc:  # noqa: BLE001 — it keeps waiting; the next look asks again
                        logger.warning(f"News-Nachprüfung {trade.symbol}: {type(exc).__name__}")
                # after the recheck too (Codex r2): an order that filled meanwhile keeps its time stop
                if (held := self._held_out(trade.id)) is not None:
                    try:
                        # counts), at the price of the deadline like the backtest, even when the PC was off
                        closed.append(self.close_now(trade.id, reason="Zeit", at=held))
                    except (TradingError, KillSwitchActive):
                        pass  # no price now / emergency stop: the next look tries again
        return closed

    def _news_recheck(self, trade: PaperTrade) -> PaperTrade | None:
        """Codex 14r2.02: the news rule was judged over the order's whole life when it was placed — a release
        added to (or moved in) the calendar since then would still be filled into. Every look asks again for
        what is left of its life; the rule says no (or cannot be checked) → the order is cancelled, never
        filled. Fills already seen up to now stand (they were legit with what was known). The core's desk
        has no calendar (``news_block`` always free): there it only watches. ``until`` is the order's end, as
        at the placement — the rule itself adds its quiet minutes after it. Returns a trade that filled and
        closed during the last walk (it must still be told)."""
        rows = self._db.query("SELECT state, expires_at FROM paper_trades WHERE id=?", (trade.id,))
        if not rows or rows[0]["state"] != "pending" or not rows[0]["expires_at"]:
            return None
        now = self._clock()
        try:
            why = self._news(now, from_wire(rows[0]["expires_at"]))
        except Exception:  # noqa: BLE001 — unclear = refused, like at the placement (Codex r3)
            why = "News-Regel nicht prüfbar"
        if not why:
            return None
        with self._lock:
            cancel_at = self._clock()
            state, result = self._reconcile(trade, cancel_at)  # a fill up to now still counts
            if state == "closed":
                return result
            if state == "checked" and self._cancel(trade.id, cancel_at, f"storniert: {why}"[:200]):
                logger.info(f"Paper-Limit {trade.symbol} storniert — {why}")
        return None

    def _held_out(self, trade_id: str) -> datetime | None:
        """An automatic trade's passed time stop (a waiting limit order never: it expires on its own)."""
        rows = self._db.query("SELECT state, hold_until FROM paper_trades WHERE id=?", (trade_id,))
        if not rows or rows[0]["state"] != "open" or not rows[0]["hold_until"]:
            return None
        held = from_wire(rows[0]["hold_until"])
        return held if self._clock() >= held else None

    def _reconcile(self, trade: PaperTrade, until: datetime | None = None) -> tuple[str, PaperTrade | None]:
        """Walk ALL finished candles since the last look: ("closed", trade) when a stop/target was hit,
        ("checked", None) when every finished candle up to now was seen without a hit, ("unclear", None)
        when data is missing — then nobody may act as if nothing had happened (Codex M6g). ``until``: only
        candles that finished by then count (a manual fill at 10:30:21 is not overtaken by a stop at :22)."""
        config = self._config()
        look_until = until or self._clock()
        for _ in range(MAX_PAGES):
            row = self._db.query(
                "SELECT checked_until, state, expires_at, hold_until FROM paper_trades WHERE id=?",
                (trade.id,),
            )[0]
            if row["state"] not in ("open", "pending"):
                return "closed", None
            pending = row["state"] == "pending"
            # a filled limit order keeps its end: the strategy candle it filled in (a market fill has none)
            fill_end = from_wire(row["expires_at"]) if row["expires_at"] else None
            since = from_wire(row["checked_until"])
            cutoff = look_until
            if pending:
                expires = from_wire(row["expires_at"]).replace(microsecond=0)
                if since >= expires:  # every candle until the end was seen: it never filled
                    with self._db.transaction() as conn:
                        conn.execute(
                            "UPDATE paper_trades SET state='expired', closed_at=?, exit_reason=?"
                            " WHERE id=? AND state='pending'",
                            (to_wire(expires), "Limit nicht gefüllt", trade.id),
                        )
                    return "checked", None
                cutoff = min(cutoff, expires)
            elif row["hold_until"]:
                held = from_wire(row["hold_until"])
                if since >= held.replace(microsecond=0):
                    # every candle up to the deadline was seen without a hit: the time exit is BOOKED here,
                    # at the deadline's price — never left open for a new entry to ignore, nor replaced by a
                    # later recovered price on a manual close (Codex 37.03)
                    try:
                        price = self._market.price_at(trade.symbol, held)
                    except TradingError:
                        return "unclear", None
                    return "closed", self._close(trade, price, "Zeit", held, config)
                cutoff = min(cutoff, held)
            # seconds inside a started minute — and for the current, unfinished minute too (Codex M6g r5)
            seconds = since.second != 0 or since.microsecond != 0 or since + timedelta(minutes=1) > cutoff
            step = timedelta(seconds=1) if seconds else timedelta(minutes=1)
            if since + step > cutoff:
                return "checked", None  # no finished candle can exist yet
            try:
                candles = self._market.candles(trade.symbol, since, interval="1s" if seconds else "1m")
            except TradingError:
                return "unclear", None
            boundary = since.replace(second=0, microsecond=0) + timedelta(minutes=1)
            candles = [c for c in candles if c[0] + step <= cutoff]
            if seconds:
                candles = [c for c in candles if c[0] < boundary]
            expected = since  # candles must follow each other without a gap
            filled = False
            for opened, first, high, low in candles:
                if opened != expected:
                    return "unclear", None  # a missing candle could hide the stop
                expected = opened + step
                stop_hit = low <= trade.stop if trade.side == "long" else high >= trade.stop
                gapped = first < trade.stop if trade.side == "long" else first > trade.stop
                stop_price = first if gapped else trade.stop
                if pending:
                    # a resting bid fills only when the price trades below it, a resting offer above it
                    if not (low < trade.entry if trade.side == "long" else high > trade.entry):
                        continue
                    # the account limits as of the fill: a loss booked meanwhile stops a waiting entry too
                    # (Codex 37.04 — the gate judged it before that loss existed)
                    # judged as of the fill candle's START: a loss later inside that candle may have come
                    # after the fill — it never cancels a fill that may already have happened (Codex r1)
                    if self._behind(trade.id, opened):
                        # another trade's candles up to this fill are not walked yet: a loss there could
                        # stop this entry — wait here, the next look decides in time order (Codex r1, 37.04)
                        if opened > since:
                            with self._db.transaction() as conn:
                                conn.execute(
                                    "UPDATE paper_trades SET checked_until=? WHERE id=? AND state='pending'",
                                    (to_wire(opened), trade.id),
                                )
                        return "unclear", None
                    if blocked := self._limits_at(opened):
                        self._cancel(trade.id, opened, f"storniert: {blocked}"[:200])
                        return "checked", None
                    if stop_hit:  # in the fill candle only the stop counts (which came first is unknown);
                        # the fill and that stop in ONE commit: a crash between them lost the stop (37.01)
                        closed = self._close(trade, stop_price, "Stop", expected, config, fill=True)
                        return "closed", closed
                    self._fill(trade.id, expected)
                    filled = True
                    break
                target_hit = (
                    trade.target is not None
                    and (fill_end is None or opened >= fill_end)
                    and (high > trade.target if trade.side == "long" else low < trade.target)
                )
                if stop_hit:
                    return "closed", self._close(trade, stop_price, "Stop", opened + step, config)
                if target_hit:
                    return "closed", self._close(trade, trade.target, "Ziel", opened + step, config)  # type: ignore[arg-type]
            if filled:
                continue  # the next pass watches the stop and the target from the fill on
            if expected == since:
                return "unclear", None  # finished candles should exist, none came
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE paper_trades SET checked_until=? WHERE id=? AND state IN ('open','pending')",
                    (to_wire(expected), trade.id),
                )
            # no shortcut here: the next pass picks the interval from the NEW cursor (minutes → the seconds
            # of the current minute) and only says "checked" when nothing finished is left (Codex M6g r6)
        return "unclear", None  # more history than one look may walk

    def _behind(self, trade_id: str, at: datetime) -> bool:
        """Another live trade whose candles before ``at`` are not walked yet (its result could change the
        account limits a fill at ``at`` must pass)."""
        return bool(
            self._db.query(
                "SELECT 1 FROM paper_trades WHERE id != ? AND state IN ('open','pending') "
                " AND checked_until < ?"
                " LIMIT 1",
                (trade_id, to_wire(at)),
            )
        )

    def _limits_at(self, at: datetime) -> str | None:
        """The account limits a waiting order must still pass when it fills (Codex 37.04): the daily loss
        stop of the fill's Berlin day and the pause after a loss — from the trades closed up to the fill,
        with the risk tier of that moment (the same rules as ``_book``)."""
        until = to_wire(at)
        pnls = [
            Decimal(r["pnl"])
            for r in self._db.query(
                "SELECT pnl FROM paper_trades WHERE state='closed' AND closed_at <= ? ORDER BY closed_at, id",
                (until,),
            )
        ]
        config = tiered(self._config(), pnls)
        equity = config.paper_start + self.topped() + sum(pnls, Decimal(0))
        day_start, _ = self._day_bounds(at)
        today = sum(
            (
                Decimal(r["pnl"])
                for r in self._db.query(
                    "SELECT pnl FROM paper_trades WHERE state='closed' AND closed_at >= ? AND closed_at <= ?",
                    (day_start, until),
                )
            ),
            Decimal(0),
        )
        if today <= -(equity * config.daily_loss_pct / 100):
            return f"Tagesverlust-Stopp ({config.daily_loss_pct} %) erreicht"
        loss = self._db.query(
            "SELECT closed_at FROM paper_trades WHERE state='closed' AND CAST(pnl AS REAL) < 0"
            " AND closed_at <= ? ORDER BY closed_at DESC LIMIT 1",
            (until,),
        )
        if loss and at - from_wire(loss[0]["closed_at"]) < config.cooldown_after_loss:
            return "Pause nach Verlust"
        return None

    def _fill(self, trade_id: str, until: datetime) -> None:
        """The waiting limit order filled in the candle that ends at ``until``."""
        with self._db.transaction() as conn:
            filled = conn.execute(
                "UPDATE paper_trades SET state='open', checked_until=? WHERE id=? AND state='pending'",
                (to_wire(until), trade_id),
            ).rowcount
            if filled and self.on_fill is not None:
                self.on_fill(conn, trade_id, until)

    def _walk_for_booking(self, config: TradingConfig, until: datetime | None = None) -> bool:
        """``reconcile_all`` before a booking; a desk with ``walk_ttl`` reuses a young walk. Lock held."""
        if (
            self._walk_ttl is not None
            and config.stage == "paper"
            and self._walked is not None
            and self._clock() - self._walked < self._walk_ttl
        ):
            return True
        clear = self.reconcile_all(until)
        if clear:  # counted from the END of the walk: one that took a minute must still serve the next picks
            self._walked = self._clock()
        return clear

    def reconcile_all(self, until: datetime | None = None) -> bool:
        """Every open trade checked up to ``until`` (now)? False = some history is missing. Lock held."""
        clear = True
        for trade in _open_first(self.open_trades()):
            state, _ = self._reconcile(trade, until)
            clear = clear and state != "unclear"
        return clear

    def close_now(self, trade_id: str, *, reason: str = "von Hand", at: datetime | None = None) -> PaperTrade:
        """Noah closes by hand at the live price — after the finished candles were looked at (a stop that
        was already hit counts, not a later recovery). ``at``: the time stop — the price at that moment."""
        self._kill.ensure_allowed()
        with self._lock:
            trade = next((t for t in self.open_trades() if t.id == trade_id), None)
            if trade is None:
                raise TradingError("Dieser Paper-Trade ist nicht (mehr) offen.")
            state, reconciled = self._reconcile(trade)
            if state == "closed":
                if reconciled is None:
                    raise TradingError("Dieser Paper-Trade wurde gerade schon geschlossen.")
                return reconciled
            if state == "unclear":
                raise TradingError("Kursverlauf seit dem letzten Blick fehlt — erst prüfen, dann schließen.")
            cancel_at = self._clock()
            state, reconciled = self._reconcile(trade, cancel_at)
            if state == "closed":
                if reconciled is None:
                    raise TradingError("Dieser Paper-Trade wurde gerade schon geschlossen.")
                return reconciled
            if state == "unclear":
                raise TradingError("Kursverlauf seit dem letzten Blick fehlt — erst prüfen, dann schließen.")
            if self._cancel(trade.id, cancel_at):  # still waiting: nothing was bought, nothing to sell
                return _trade(self._db.query("SELECT * FROM paper_trades WHERE id=?", (trade.id,))[0])
            if at is None:
                price, filled = self._market.quote(trade.symbol).price, self._clock()
            else:
                price, filled = self._market.price_at(trade.symbol, at), at
            state, reconciled = self._reconcile(trade, filled)  # again, up to the fill: a candle may have
            # finished during the quote — but nothing after the fill counts
            if state == "closed":
                if reconciled is None:
                    raise TradingError("Dieser Paper-Trade wurde gerade schon geschlossen.")
                return reconciled
            if state == "unclear":
                raise TradingError("Kursverlauf seit dem letzten Blick fehlt — erst prüfen, dann schließen.")
            self._kill.ensure_allowed()
            result = self._close(trade, price, reason, filled, self._config())
            if result is None:
                raise TradingError("Dieser Paper-Trade wurde gerade schon geschlossen.")
            return result

    def _cancel(self, trade_id: str, at: datetime, reason: str = "storniert") -> bool:
        with self._db.transaction() as conn:
            return (
                conn.execute(
                    "UPDATE paper_trades SET state='expired', closed_at=?, exit_reason=?"
                    " WHERE id=? AND state='pending'",
                    (to_wire(at), reason, trade_id),
                ).rowcount
                == 1
            )

    def _close(
        self,
        trade: PaperTrade,
        price: Decimal,
        reason: str,
        at: datetime,
        config: TradingConfig,
        *,
        fill: bool = False,
    ) -> PaperTrade | None:
        """Book the exit. ``fill``: a waiting order filled in this same candle — the fill and the exit are
        one commit (Codex 37.01)."""
        sign = Decimal(1) if trade.side == "long" else Decimal(-1)
        _, maker, taker = _fees(config, True)
        if reason in ("Stop", "Zeit"):
            price = (price * (1 - sign * config.slippage_pct / 100)).quantize(Decimal("0.00000001"))
        fee_out = trade.qty * price * (maker if reason == "Ziel" else taker)  # the target rests as a limit
        row = self._db.query("SELECT fee FROM paper_trades WHERE id=?", (trade.id,))[0]
        pnl = (sign * (price - trade.entry) * trade.qty - Decimal(row["fee"]) - fee_out).quantize(
            Decimal("0.0001")
        )
        result_r = (pnl / trade.risk).quantize(Decimal("0.01")) if trade.risk > 0 else Decimal(0)
        with self._db.transaction() as conn:
            if fill:
                filled = conn.execute(
                    "UPDATE paper_trades SET state='open', checked_until=? WHERE id=? AND state='pending'",
                    (to_wire(at), trade.id),
                ).rowcount
                if not filled:
                    return None
                if self.on_fill is not None:
                    self.on_fill(conn, trade.id, at)
            done = conn.execute(
                "UPDATE paper_trades SET state='closed', closed_at=?, exit=?, exit_reason=?, pnl=?, "
                "result_r=?"
                " WHERE id=? AND state='open'",
                (to_wire(at), str(price), reason, str(pnl), str(result_r), trade.id),
            )
            if done.rowcount != 1:
                return None
            return _trade(conn.execute("SELECT * FROM paper_trades WHERE id=?", (trade.id,)).fetchone())

    def unannounced(self) -> list[PaperTrade]:
        """Opened or closed trades not yet told (announced: 0 nothing, 1 the opening, 2 the closing)."""
        rows = self._db.query(
            "SELECT * FROM paper_trades WHERE (state='open' AND announced < 1) OR (state='closed' AND "
            "announced < 2)"
            " ORDER BY opened_at"
        )
        return [_trade(r) for r in rows]

    def mark_announced(self, trade: PaperTrade) -> None:
        level = 2 if trade.state == "closed" else 1
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE paper_trades SET announced=? WHERE id=? AND announced < ?", (level, trade.id, level)
            )

    # live: does not exist --------------------------------------------------------------------------------
    def live_order(self, order: Order) -> None:
        """Stage 3 is not built. Without Noah's flag, the live stage and met criteria it is refused — and
        with them too, until the exchange path exists (PLAN §14). Never a real order from here."""
        config = self._config()
        if not config.live_enabled or config.stage != "live":
            raise TradingRefused("Live-Orders sind gesperrt — nur Paper. (Das Flag setzt nur Noah selbst.)")
        progress = live_progress(self.journal_stats())
        if not all(ok for _, ok, _ in progress):
            raise TradingRefused("Stufe-3-Kriterien nicht erfüllt — weiter Paper.")
        raise TradingRefused("Live-Handel ist noch nicht gebaut (Börse wird erst dann gewählt).")

    # journal import + stats ------------------------------------------------------------------------------
    def import_trade_desk(self, raw: str) -> tuple[int, int]:
        """Noah's Trade-Desk JSON export → his journal (no screenshots). Returns (new, not counted): rows
        that are open/cancelled, duplicates under a new id or incomplete never count for stage 3 (37.10)."""
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise TradingError("Das ist kein Trade-Desk-Export (kein JSON).") from None
        if not isinstance(data, list):
            raise TradingError("Das ist kein Trade-Desk-Export (keine Liste).")
        if len(data) > MAX_IMPORT:  # never cut silently: the last losses would be missing (37.11)
            raise TradingError(f"Export zu groß (über {MAX_IMPORT} Trades) — bitte in Teilen exportieren.")
        now = to_wire(self._clock())
        added = skipped = 0
        with self._db.transaction() as conn:
            # a twin is looked for only among EARLIER imports: two equal trades in one export are two trades
            before = conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM journal_import").fetchone()[0]
            for item in data:
                if not isinstance(item, dict) or item.get("id") is None:
                    skipped += 1
                    continue
                if len(str(item["id"])) > 200:  # a cut id could collide with another (37.11)
                    raise TradingError("Trade-ID länger als 200 Zeichen — nichts importiert.")
                status = str(item.get("status") or "closed").strip().lower()
                if status not in _FINISHED:  # an open or cancelled trade is no result yet (37.10)
                    skipped += 1
                    continue

                def num(key: str, item: dict[str, Any] = item) -> str | None:
                    value = item.get(key)
                    try:
                        number = float(value) if value not in (None, "") else math.nan
                    except (TypeError, ValueError):
                        return None
                    return str(number) if math.isfinite(number) else None

                held = item.get("ruleHeld")
                row = {
                    "datetime": str(item.get("datetime") or "")[:40],
                    "asset": str(item.get("asset") or "")[:40],
                    "direction": str(item.get("direction") or "")[:10],
                    "entry": num("entry"),
                    "stop": num("stop"),
                    "result_r": num("resultR"),
                }
                twin = conn.execute(  # the same trade re-exported under a new id (37.10)
                    "SELECT 1 FROM journal_import WHERE id != ? AND datetime=? AND asset=? AND direction=?"
                    " AND entry IS ? AND stop IS ? AND result_r IS ? AND rowid <= ?",
                    (str(item["id"]), *row.values(), before),
                ).fetchone()
                if twin is not None:
                    skipped += 1
                    continue
                done = conn.execute(
                    "INSERT OR IGNORE INTO journal_import (id, datetime, asset, direction, setup, entry, "
                    "stop, tp,"
                    " result_r, rule_held, lesson, imported_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        str(item["id"]),
                        row["datetime"],
                        row["asset"],
                        row["direction"],
                        str(item.get("setup") or "")[:80],
                        row["entry"],
                        row["stop"],
                        num("tp"),
                        row["result_r"],
                        None if not isinstance(held, bool) else int(held),
                        str(item.get("lesson") or "")[:500],
                        now,
                    ),
                )
                added += done.rowcount
                if done.rowcount and not _journal_counts(row):
                    skipped += 1  # stored for its lesson, but never stage-3 evidence (37.10)
        return added, skipped

    def journal_stats(self) -> dict[str, Any]:
        """Over Noah's imported journal + Ace's closed paper trades, in MONEY (Codex 37.09): Ace's trades with
        their real P&L (a 5 % tier loses five times a 1 % one), Noah's journal knows only R → R × the
        configured risk of the start balance. Drawdown = deepest fall from the running equity peak."""
        start = self._config().paper_start
        risk_cash = start * self._config().risk_pct / 100
        results: list[tuple[datetime, Decimal, bool | None]] = []
        for r in self._db.query("SELECT * FROM journal_import WHERE result_r IS NOT NULL"):
            if not _journal_counts(r):  # incomplete rows (also ones imported before 37.10) prove nothing
                continue
            held = None if r["rule_held"] is None else bool(r["rule_held"])
            results.append((_moment(r["datetime"]), Decimal(r["result_r"]) * risk_cash, held))
        marks = ",".join("?" * len(NOT_FOR_LIVE))
        for r in self._db.query(
            f"SELECT closed_at, pnl FROM paper_trades WHERE state='closed' AND source NOT IN ({marks})",  # noqa: S608 — fixed placeholders
            NOT_FOR_LIVE,
        ):
            results.append(
                (_moment(r["closed_at"]), Decimal(r["pnl"]), True)
            )  # Ace's gate only opens rule-conform trades
        results.sort(key=lambda x: x[0])
        wins = sum((m for _, m, _ in results if m > 0), Decimal(0))
        losses = -sum((m for _, m, _ in results if m < 0), Decimal(0))
        held = sum(1 for _, _, h in results if h is True)  # unknown counts as not held (Codex M6g)
        equity = peak = start
        worst = Decimal(0)
        for _, money, _ in results:
            equity += money
            peak = max(peak, equity)
            worst = max(worst, (peak - equity) / peak * 100)
        return {
            "trades": len(results),
            "rule_adherence_pct": (Decimal(held) / len(results) * 100) if results else None,
            "profit_factor": (wins / losses) if losses > 0 else (None if wins == 0 else Decimal("Infinity")),
            "max_drawdown_pct": worst,
        }


def live_progress(stats: dict[str, Any]) -> list[tuple[str, bool, str]]:
    """Stage-3 criteria (PLAN §14, Brain „Skill-Phase-zu-Live-Trading-Kriterien“): (label, met, value)."""
    trades, rules, pf, dd = (
        stats["trades"],
        stats["rule_adherence_pct"],
        stats["profit_factor"],
        stats["max_drawdown_pct"],
    )
    return [
        (f"≥ {LIVE_CRITERIA['trades']} Trades", trades >= LIVE_CRITERIA["trades"], str(trades)),
        (
            f"Regeltreue ≥ {LIVE_CRITERIA['rule_adherence_pct']} %",
            rules is not None and rules >= LIVE_CRITERIA["rule_adherence_pct"],
            "–" if rules is None else f"{rules:.0f} %",
        ),
        (
            f"Profit-Faktor > {LIVE_CRITERIA['profit_factor']}",
            pf is not None and pf > Decimal(str(LIVE_CRITERIA["profit_factor"])),
            "–" if pf is None else ("∞ (noch kein Verlust)" if pf.is_infinite() else f"{pf:.2f}"),
        ),
        (
            f"Max. Drawdown < {LIVE_CRITERIA['max_drawdown_pct']} %",
            trades > 0 and dd < LIVE_CRITERIA["max_drawdown_pct"],
            f"{dd:.1f} %",
        ),
    ]
