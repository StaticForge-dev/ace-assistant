"""1-minute prices for the event study (PLAN §14): Binance's public market-data mirror, no account, no key.

Only what the study needs: the closes of the minutes around one release (a few dozen candles, one request per
asset and release). EUR/USD comes from Binance's EUR/USDT pair (2026-10-29): Dukascopy refuses automated
requests (429) and HistData only has a web form; USDT tracks USD closely, the pair trades every few seconds
(~20 000 trades a day, 1-min history back to 2023) — a stand-in, named so where shown (``ASSET_LABELS``)."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .official import Download, SourceError, download

BINANCE_KLINES = "https://data-api.binance.vision/api/v3/klines"
#: asset → Binance symbol (fixed — the config can choose among these, never add a URL)
BINANCE_SYMBOLS = {"BTC": "BTCUSDT", "ETH": "ETHUSDT", "EURUSDT": "EURUSDT"}
# stored under what it measures (EUR/USDT, not EUR/USD): a real EUR/USD source later gets its own asset key
ASSET_LABELS = {"EURUSDT": "EUR/USDT (≈ EUR/USD)"}
MAX_CANDLES = 200
#: 1 Jan 3000 in milliseconds — candles beyond that are not real
MAX_MS = 32_503_680_000_000

Closes = dict[datetime, float]


@dataclass(frozen=True)
class PriceWindow:
    """The closes of one window AND what they came from: the raw answer, the URL (symbol, window) — so a
    reaction can be recomputed or checked later against exactly what Binance said."""

    closes: Closes
    raw: str
    url: str
    symbol: str


Prices = Callable[[str, datetime, datetime], PriceWindow | None]


def parse_klines(body: bytes) -> Closes:
    """Binance kline rows ``[open_ms, open, high, low, close, …]`` → {open time (UTC): close}. Rows that are
    not of that shape are dropped; a body that is not a list raises."""
    data = json.loads(body.decode("utf-8"))
    if not isinstance(data, list) or len(data) > MAX_CANDLES * 2:
        raise ValueError("keine Kerzen")
    out: Closes = {}
    for row in data:
        if not isinstance(row, list) or len(row) < 5:
            continue
        opened, close = row[0], row[4]
        if isinstance(opened, bool) or not isinstance(opened, int) or opened % 60_000:
            continue  # not a whole minute: not a 1-minute candle
        if not 0 < opened < MAX_MS:
            continue  # outside any date Python can hold — hostile, not a candle
        try:
            price = float(close) if isinstance(close, str) else math.nan
        except ValueError:
            continue
        if math.isfinite(price) and price > 0:
            out[datetime.fromtimestamp(opened / 1000, UTC)] = price
    return out


def binance_closes(
    asset: str, start: datetime, end: datetime, *, fetch: Download = download, timeout_s: float = 10.0
) -> PriceWindow | None:
    """Closes of the candles that OPEN in [start, end), with the raw answer. None = not available (unknown
    asset, source down, unreadable answer)."""
    symbol = BINANCE_SYMBOLS.get(asset)
    if symbol is None:
        return None
    minutes = int((end - start) / timedelta(minutes=1))
    if not 0 < minutes <= MAX_CANDLES:
        return None
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000) - 1
    url = (
        f"{BINANCE_KLINES}?symbol={symbol}&interval=1m&startTime={start_ms}&endTime={end_ms}&limit={minutes}"
    )
    try:
        body = fetch(url, timeout_s=timeout_s)
        closes = parse_klines(body)
    except (SourceError, ValueError, UnicodeDecodeError, RecursionError):
        return None
    kept = {moment: price for moment, price in closes.items() if start <= moment < end}
    return PriceWindow(kept, body.decode("utf-8", "replace"), url, symbol)
