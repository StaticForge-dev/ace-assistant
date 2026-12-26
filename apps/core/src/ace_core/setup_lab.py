"""Setup-Forscher: Claude proposes trading rules, only the code judges them. Paper only.

The playbook's setups found no edge, and a bot bought elsewhere would not find one either. So Ace looks for
rules itself, under the process the Brain asks for, and honest about how easily a search fools itself:

* **No code from a model.** A rule is data in a small language (``parse_rules``): up to five comparisons of
  fixed features, a stop in ATR, a reward/risk. Model output is untrusted; what does not fit is dropped.
* **Long only, spot, finished 1-hour candles, under the same regime filter** as the playbook. Every rule runs
  through ``playbook.simulate``: one account, fees, slippage, session, daily limits, the paper gate's sizing.
* **Claude only ever sees the learning part.** Test numbers never reach a prompt: not even whether a rule
  passed. A new rule is simulated, its learning-part numbers are stored and shown in later rounds.
  The boundary is fixed by the first round and never moves, and candidates run on candles before it only.
* **One shot at the test part.** Per round only the best rule that clears the learning gate is judged on the
  test part, once, and that look is booked before a test candle is touched. It never gets a second try: a
  rule's id is its normalised content, and a rule that trades exactly like an earlier one gets no look either.
* **A fixed bar for a fixed number of looks.** Next to the playbook's ``judge`` a rule needs a t-value above
  the Bonferroni bound for ``LOOK_BUDGET`` looks, the 39 of the first backtest included: decided before the
  first look, so the false-positive rate stays bounded however the search goes. Then the lab stops.
* **A rule that passes trades paper only**, through the normal risk gate (``trading_view.Scanner``), under
  exactly the rules it was tested with (fingerprint). Nothing here can reach a real order.

Limits: the 39 earlier looks saw part of today's test candles, they are counted but cannot be undone. The
two-year window moves on while the boundary stays, so the learning part shrinks: after about a year a fresh
boundary needs Noah's decision. Passing says a rule looked good in the past, nothing certain about the future.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import math
import re
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from statistics import NormalDist, mean, stdev
from typing import Any

from ace_kernel.clock import Clock, from_wire, system_clock, to_wire

from .official import Download, download
from .playbook import (
    STEP,
    WARMUP,
    PlaybookConfig,
    Prepared,
    Signal,
    SimTrade,
    coarser,
    fingerprint,
    in_sample,
    judge,
    load_history,
    out_of_sample,
    pf_text,
    simulate,
    stats,
)
from .trading import TradingConfig, TradingError

MAX_RULES = 5  # per answer of the model
TIMEFRAMES = ("15m", "30m", "1h", "4h")
FINE = ("15m", "30m")  # built from 15-minute candles (``load_history(interval="15m")``)
MAX_CONDITIONS = 5
MIN_CONDITIONS = 2  # a single comparison is a filter, not a setup
MIN_TRADES_LEARN = 40
MIN_PF_LEARN = 1.15
PRIOR_TESTS = 39
MAX_LOOKS = 100  # about two years of weekly rounds
LOOK_BUDGET = PRIOR_TESTS + MAX_LOOKS
ALPHA = 0.05
T_MARGIN = 0.01
EVERY = timedelta(days=7)  # automatic rounds
EVERY_ASKED = timedelta(days=1)
STALE = timedelta(hours=1)
SHOWN_RULES = 30  # earlier rules a prompt may list

_WINDOWS = {"high_24": 24, "low_24": 24, "high_48": 48, "low_48": 48, "high_120": 120, "low_120": 120}
_BACK = {"close_24": 24, "close_168": 168}
ATR_AVG = 120
TIME = ("hour", "weekday")  # only against a number: an hour is no price
FUNDING = "funding"
ONLY_CONST = (*TIME, FUNDING)
_OI = {"oi": 0, "oi_24": 24, "oi_168": 168}
POSITIONING = (FUNDING, *_OI)
HIGHER = ("h4_close", "h4_ema20", "h4_ema50", "h4_ema200", "h4_rsi14", "h4_atr")
FEATURES = (
    "open", "high", "low", "close", "prev_close", "volume", "vol_avg20", "ema20", "ema50", "ema200", "atr",
    "body", "range", "lower_wick", "upper_wick", "rsi14", *_WINDOWS, *_BACK, "atr_avg120", *TIME,
    *POSITIONING, *HIGHER,
)  # fmt: skip
CONST = "const"
_NAME = re.compile(r"[^\w äöüÄÖÜß.,:+%/-]")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS setup_lab_rules (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, why TEXT NOT NULL, rule TEXT NOT NULL,
    state TEXT NOT NULL, fingerprint TEXT NOT NULL, learn TEXT NOT NULL,
    test TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS setup_lab_rounds (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL, finished_at TEXT,
    state TEXT NOT NULL, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS setup_lab_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
#: the newest round that holds the lock: all but a dead one (``STALE``) that surely never asked Claude
#: (``asked_at=''``; NULL = written by older code, unknown → counts, Codex r1)
_LAST_COUNTED = (
    "SELECT MAX(started_at) AS last FROM setup_lab_rounds WHERE NOT (IFNULL(asked_at, '-') = '' "
    "AND (state = 'abgebrochen' OR (state = 'running' AND started_at < ?)))"
)
#: state: lern (only the learning part was simulated) · im_test (look booked, counts for good) ·
#: durchgefallen (final) · bestanden (trades paper)


@dataclass(frozen=True)
class Condition:
    a: str
    op: str  # > or <
    b: str  # a feature, or ``const``: then ``x`` is the number itself
    x: float = 1.0

    def canonical(self) -> tuple[str, str, str, float]:
        """``close < ema20`` and ``ema20 > close`` are one comparison."""
        if self.b != CONST and self.op == "<":
            return (self.b, ">", self.a, round(1 / self.x, 6))
        return (self.a, self.op, self.b, self.x)


@dataclass(frozen=True)
class Rule:
    name: str
    why: str
    conditions: tuple[Condition, ...]
    stop_atr: float
    rr: float
    tf: str = "1h"

    @property
    def id(self) -> str:
        """The content only: another name for the same rule is the same rule, it gets no second look."""
        blob = sorted({c.canonical() for c in self.conditions})
        tf = [self.tf] if self.tf != "1h" else []  # the ids of every 1h rule stay what they were
        text = json.dumps([blob, self.stop_atr, self.rr, *tf], sort_keys=True)
        return hashlib.sha256(text.encode()).hexdigest()[:12]

    @property
    def setup(self) -> str:
        return f"lab_{self.id}"

    @property
    def uses_positioning(self) -> bool:
        """Reads funding or open interest: the scanner must load them (``playbook.with_positioning``)."""
        return any(c.a in POSITIONING or c.b in POSITIONING for c in self.conditions)

    @property
    def fine(self) -> bool:
        """A 15/30-minute rule: the lab needs 15-minute history, the scanner looks every quarter hour."""
        return self.tf in FINE

    @property
    def uses_higher(self) -> bool:
        """Reads the 4h candle: the scanner must fetch enough hours for it (``playbook.scan(coarse=…)``)."""
        return any(c.a in HIGHER or c.b in HIGHER for c in self.conditions)


def _number(value: Any, low: float, high: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = round(float(value), 3)
    except OverflowError:  # a JSON integer with hundreds of digits
        return None
    return number if math.isfinite(number) and low <= number <= high else None


def _condition(raw: Any) -> Condition | None:
    if not isinstance(raw, dict):
        return None
    a, op, b = raw.get("a"), raw.get("op"), raw.get("b")
    if a not in FEATURES or op not in (">", "<") or (b not in FEATURES and b != CONST) or a == b:
        return None
    if (a in ONLY_CONST or b in ONLY_CONST) and b != CONST:
        return None
    if (a in _OI or b in _OI) and not (a in _OI and b in _OI):
        return None
    x = _number(raw.get("x", 1.0), -1000.0, 1000.0) if b == CONST else _number(raw.get("x", 1.0), 0.1, 10.0)
    return None if x is None else Condition(str(a), str(op), str(b), x)


def parse_rules(answer: str) -> list[Rule]:
    """The model's answer → valid rules, nothing else. Whatever does not fit the language is dropped."""
    start, end = (answer or "").find("{"), (answer or "").rfind("}")
    try:
        data = json.loads(answer[start : end + 1]) if 0 <= start < end else {}
    except (ValueError, RecursionError):
        return []
    raw_rules = data.get("rules") if isinstance(data, dict) else None
    rules: dict[str, Rule] = {}
    for raw in raw_rules[: MAX_RULES * 2] if isinstance(raw_rules, list) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("conditions"), list):
            continue
        conditions = [_condition(c) for c in raw["conditions"][: MAX_CONDITIONS + 1]]
        stop, rr = _number(raw.get("stop_atr"), 0.5, 3.0), _number(raw.get("rr"), 1.5, 4.0)
        tf = raw.get("tf", "1h")
        if (
            tf not in TIMEFRAMES
            or None in conditions
            or stop is None
            or rr is None
            or not MIN_CONDITIONS <= len(conditions) <= MAX_CONDITIONS
            or len({c.canonical() for c in conditions if c is not None}) != len(conditions)
            or (tf == "4h" and any(c is not None and {c.a, c.b} & set(HIGHER) for c in conditions))
        ):
            continue  # a 4h rule reading „the 4h candle“ would only read itself
        rule = Rule(
            _NAME.sub("", str(raw.get("name") or ""))[:60].strip() or "Regel",
            _NAME.sub("", str(raw.get("why") or ""))[:200].strip(),
            tuple(c for c in conditions if c is not None),
            stop,
            rr,
            str(tf),
        )
        rules.setdefault(rule.id, rule)
    return list(rules.values())[:MAX_RULES]


def rule_from_json(text: str) -> Rule:
    data = json.loads(text)
    return Rule(
        data["name"],
        data["why"],
        tuple(Condition(**c) for c in data["conditions"]),
        data["stop_atr"],
        data["rr"],
        data.get("tf", "1h"),
    )


def _rsi(prep: Prepared, n: int = 14) -> list[float | None]:
    closes = [b.c for b in prep.bars]
    out: list[float | None] = [None] * len(closes)
    gain = loss = 0.0
    for i in range(1, len(closes)):
        move = closes[i] - closes[i - 1]
        up, down = max(move, 0.0), max(-move, 0.0)
        if i <= n:
            gain, loss = gain + up / n, loss + down / n
            if i < n:
                continue
        else:
            gain, loss = (gain * (n - 1) + up) / n, (loss * (n - 1) + down) / n
        out[i] = 100.0 if loss == 0 else 100 - 100 / (1 + gain / loss)
    return out


class Detector:
    """A rule on the FINISHED candle ``i``: only data up to and including ``i``, like ``playbook.detect``."""

    def __init__(self, rule: Rule, higher: dict[str, Prepared] | None = None) -> None:
        """``higher``: the 4h candles per market (the lab: built from the hours BEFORE the window too, so
        they are warmed up); missing → built from the hourly candles the scanner hands in."""
        self.rule = rule
        self._higher = {} if higher is None else higher  # the scanner fills a shared dict per market
        #: the Prepared stays referenced: its id cannot be reused while the values are here
        self._rsi: dict[int, tuple[Prepared, list[float | None]]] = {}
        self._four: dict[int, tuple[Prepared, Prepared]] = {}
        self._closes: dict[int, tuple[Prepared, list[datetime]]] = {}

    def _higher_at(self, prep: Prepared, i: int, symbol: str) -> tuple[Prepared, int] | None:
        """The newest 4h candle that had CLOSED when candle ``i`` closed, warmed up like a 4h rule's."""
        four = self._higher.get(symbol)
        if four is None:
            known = self._four.get(id(prep))
            if known is None:
                known = self._four[id(prep)] = (prep, coarser(prep, STEP["4h"] // prep.step))
            four = known[1]
        closes = self._closes.get(id(four))
        if closes is None:
            closes = self._closes[id(four)] = (four, [b.t + four.step for b in four.bars])
        k = bisect.bisect_right(closes[1], prep.bars[i].t + prep.step) - 1
        # shortcut: the EMAs start where the series starts (lab and scanner differ there, as for every 1h/4h
        # rule) — after WARMUP candles the seed is ~e^-10 of itself (test: parity < 1e-4); only a condition
        # sitting exactly on its boundary could flip. Upgrade: one shared start point if that ever shows up.
        return (four, k) if k >= WARMUP else None

    def _rsi_of(self, prep: Prepared) -> list[float | None]:
        known = self._rsi.get(id(prep))
        if known is None:
            known = self._rsi[id(prep)] = (prep, _rsi(prep))
        return known[1]

    def _value(self, prep: Prepared, i: int, name: str) -> float | None:
        bar = prep.bars[i]
        if name in _WINDOWS:
            window = prep.bars[i - _WINDOWS[name] : i]  # the candles BEFORE this one
            return max(b.h for b in window) if name.startswith("high") else min(b.l for b in window)
        if name in _BACK:
            return prep.bars[i - _BACK[name]].c
        if name == "atr_avg120":
            known = [a for a in prep.atr14[i - ATR_AVG : i] if a is not None]
            return sum(known) / len(known) if known else None
        if name == "hour":
            return float(bar.t.hour)
        if name == "weekday":
            return float(bar.t.weekday())
        if name == FUNDING:
            return prep.funding[i] if i < len(prep.funding) else None  # not loaded → the rule stays silent
        if name in _OI:
            k = i - _OI[name]
            return prep.oi[k] if 0 <= k < len(prep.oi) else None
        simple = {"open": bar.o, "high": bar.h, "low": bar.l, "close": bar.c, "volume": bar.v}
        if name in simple:
            return simple[name]
        if name == "rsi14":
            return self._rsi_of(prep)[i]
        return {
            "prev_close": prep.bars[i - 1].c,
            "vol_avg20": prep.vol20[i - 1],
            "ema20": prep.ema20[i],
            "ema50": prep.ema50[i],
            "ema200": prep.ema200[i],
            "atr": prep.atr14[i],
            "body": abs(bar.c - bar.o),
            "range": bar.h - bar.l,
            "lower_wick": min(bar.o, bar.c) - bar.l,
            "upper_wick": bar.h - max(bar.o, bar.c),
        }[name]

    def __call__(self, prep: Prepared, i: int, symbol: str) -> list[Signal]:
        if prep.step != STEP[self.rule.tf]:
            return []  # a 4h rule never fires on hourly candles, nor a 1h rule on 4h ones
        if i < WARMUP or i >= len(prep.bars) or prep.regime[i] is not True:
            return []  # defence first, as in the playbook
        atr = prep.atr14[i]
        if not atr:
            return []
        higher = self._higher_at(prep, i, symbol) if self.rule.uses_higher else None

        def value(name: str) -> float | None:
            if name in HIGHER:  # „h4_ema50“ = ema50 of the 4h candle; unknown → the rule stays silent
                return None if higher is None else self._value(higher[0], higher[1], name[3:])
            return self._value(prep, i, name)

        for c in self.rule.conditions:
            left = value(c.a)
            base = 1.0 if c.b == CONST else value(c.b)
            if left is None or base is None:
                return []
            right = base * c.x
            if not (left > right if c.op == ">" else left < right):
                return []
        bar = prep.bars[i]
        risk = self.rule.stop_atr * atr
        return [
            Signal(
                self.rule.setup,
                symbol,
                # the open of the candle's LAST hour: „+1 h“ is then its close for the scanner's freshness
                # check and for resolving an observation — on 4h candles too (never inside the signal candle);
                # a 15/30-minute candle: its own open (``playbook.signal_close``)
                bar.t + prep.step - min(prep.step, STEP["1h"]),
                bar.c,
                bar.c - risk,
                bar.c + self.rule.rr * risk,
                self.rule.name,
            )
        ]


def required_t(trades: int) -> float:
    """The t-value a rule needs: one-sided Bonferroni over every look the budget allows, the Student t
    quantile for ``trades`` results by its Cornish-Fisher expansion + ``T_MARGIN`` (the standard library has
    no t distribution; a test checks the sum stays above the exact quantile from 20 trades on)."""
    z = NormalDist().inv_cdf(1 - ALPHA / LOOK_BUDGET)
    v = max(trades - 1, 1)
    return (
        z
        + (z**3 + z) / (4 * v)
        + (5 * z**5 + 16 * z**3 + 3 * z) / (96 * v**2)
        + (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / (384 * v**3)
        + T_MARGIN
    )


def t_value(trades: Sequence[SimTrade]) -> float:
    results = [t.r for t in trades]
    if len(results) < 2 or stdev(results) == 0:
        return 0.0
    return mean(results) / (stdev(results) / math.sqrt(len(results)))


EXTRA_WARMUP = 3 * WARMUP + 4


def _drop(prep: Prepared, n: int) -> Prepared:
    return Prepared(
        prep.bars[n:], prep.ema20[n:], prep.ema50[n:], prep.ema200[n:], prep.atr14[n:], prep.vol20[n:],
        prep.regime[n:], prep.step, prep.funding[n:], prep.oi[n:],
    )  # fmt: skip


#: 15-minute candles before the window on top of ``WARMUP``: a 30-minute candle needs ``WARMUP`` of its own
FINE_EXTRA = WARMUP + 2
FINE_WARMUP = WARMUP + FINE_EXTRA


def _by_timeframe(
    preps: dict[str, Prepared], rules: Sequence[Rule], fine: dict[str, Prepared] | None = None
) -> dict[str, dict[str, Prepared]]:
    """``preps`` = hourly markets fetched with ``EXTRA_WARMUP`` more hours: the 1h rules get exactly their
    usual window (the extra hours dropped — comparable with earlier rounds), the 4h candles all of them.
    ``fine`` = the same markets in 15-minute candles (``FINE_WARMUP`` before the window), 15/30-min rules."""
    out = {"1h": {symbol: _drop(prep, EXTRA_WARMUP) for symbol, prep in preps.items()}}
    if any(rule.tf == "4h" or rule.uses_higher for rule in rules):
        out["4h"] = {symbol: coarser(prep, 4) for symbol, prep in preps.items()}
    if any(rule.fine for rule in rules):
        if fine is None:
            raise TradingError("15-Minuten-Kerzen fehlen für eine kurze Regel.")
        out["15m"] = {symbol: _drop(prep, FINE_EXTRA) for symbol, prep in fine.items()}
        out["30m"] = {symbol: coarser(prep, 2) for symbol, prep in fine.items()}
    return out


def _learning(prep: Prepared, cut: datetime) -> Prepared:
    """Only the candles that closed before the boundary: candidates never run over a test candle."""
    n = sum(1 for bar in prep.bars if bar.t + prep.step <= cut)
    return Prepared(
        prep.bars[:n], prep.ema20[:n], prep.ema50[:n], prep.ema200[:n], prep.atr14[:n], prep.vol20[:n],
        prep.regime[:n], prep.step, prep.funding[:n], prep.oi[:n],
    )  # fmt: skip


def _behaviour(trades: Sequence[SimTrade]) -> str:
    """What a rule really did: a filler condition that changes nothing gets no second look either."""
    text = json.dumps([[to_wire(t.entry_at), t.symbol, round(t.r, 6)] for t in trades])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def learn_problem(part: dict[str, Any]) -> str | None:
    if part["trades"] < MIN_TRADES_LEARN:
        return f"zu wenige Trades ({part['trades']})"
    if part["profit_factor"] is None or part["profit_factor"] < MIN_PF_LEARN:
        return f"Profit-Faktor {pf_text(part)}"
    return None


SYSTEM = (
    "Du entwirfst mechanische Handelsregeln als JSON. Du gibst keine Anlageberatung und entscheidest über "
    "keinen Trade: ein Programm prüft jede Regel. Antworte nur mit dem JSON-Objekt, ohne Text darum."
)


def prompt(cfg: PlaybookConfig, trading: TradingConfig, tried: Sequence[dict[str, Any]]) -> str:
    seen = (
        "\n".join(f"- {t['rule']} → Lern-Teil: {t['learn']}" for t in tried[:SHOWN_RULES]) or "(noch keine)"
    )
    return (
        "Gesucht sind Long-Regeln für Krypto-Spot auf fertigen 15-Minuten-, 30-Minuten-, 1-Stunden- oder "
        "4-Stunden-Kerzen, ein Konto "
        "über diese Märkte: "
        f"{', '.join(trading.allowlist)}.\n"
        f"Fest vorgegeben: nur solange der Tagesschluss über dem {cfg.regime_sma_days}-Tage-Schnitt liegt, "
        f"Einstieg als Limit-Kauf zum Schluss der Signal-Kerze, gültig eine Kerze — gefüllt nur, "
        "wenn der Kurs "
        f"darunter handelt, sonst kein Trade (Maker {trading.maker_fee_pct} %); Ziel als Limit-Verkauf "
        f"(Maker, erst wenn der Kurs darüber handelt), Stop als Markt-Order ({trading.fee_pct} % + Schlupf "
        f"{cfg.slippage_pct} %), "
        + (
            f"nach {trading.max_hold.total_seconds() / 3600:g} Stunden wird jeder Trade zum Marktpreis "
            "geschlossen "
            "(Zeit-Stopp: Ziele müssen in dieser Zeit erreichbar sein), "
            if trading.max_hold is not None
            else ""
        )
        + f"höchstens {trading.max_trades_per_day} Trades am Tag, Stop vor Ziel in einer Kerze.\n\n"
        f'Format: {{"rules": [Regel, …]}}, höchstens {MAX_RULES} Regeln.\n'
        'Regel: {"name": "kurz", "why": "ein Satz", "tf": "15m", "30m", "1h" oder "4h", "conditions": '
        "[Bedingung, …], "
        '"stop_atr": 0.5–3, "rr": 1.5–4}\n'
        "tf: Kerzenlänge, gilt für alle Merkmale (high_24 = 24 Kerzen, auf 4h also 4 Tage). Die Gebühren "
        "kosten auf 15-min-Kerzen etwa 0,2 R je Trade, auf 30 min etwa 0,13 R, auf 1h etwa 0,1 R, "
        "auf 4h etwa 0,05 R — kurze Kerzen brauchen also einen deutlich größeren Vorteil. Weil der "
        "Einstieg erst nach einem "
        "Rücksetzer unter den Schlusskurs füllt, füllen Ausbrüche, die sofort weiterlaufen, oft nicht.\n"
        f"{MIN_CONDITIONS}–{MAX_CONDITIONS} Bedingungen, alle müssen gelten.\n"
        'Bedingung: {"a": Merkmal, "op": ">" oder "<", "b": Merkmal, "x": Faktor 0.1–10}: a op b × x.\n'
        'Mit einer Zahl: {"a": "rsi14", "op": "<", "b": "const", "x": 30}.\n'
        f"Merkmale: {', '.join(FEATURES)}.\n"
        "high_N/low_N: Hoch/Tief der N Kerzen vor dieser. vol_avg20: Volumen-Schnitt der 20 Kerzen davor.\n"
        "close_24/close_168: Schluss 24 bzw. 168 Kerzen davor (Momentum über 1 bzw. 7 Tage). atr_avg120: "
        "ATR-Schnitt der 120 Kerzen davor (Volatilitäts-Regime). hour: Stunde der Kerze in UTC (0–23), "
        "weekday: 0 = Montag … 6 = Sonntag — beide nur mit einer Zahl vergleichen.\n"
        "funding: Funding-Satz der Perpetual-Futures (Binance) in Basispunkten je Abrechnung (meist 8 h, "
        "1 = 0,01 %, üblich 0–1), zuletzt vor Kerzenschluss abgerechnet; hoch = viele gehebelte Longs, "
        "negativ = Shorts zahlen. Nur mit einer Zahl vergleichen.\n"
        "oi / oi_24 / oi_168: offene Futures-Positionen (Open Interest, Bybit, in Coins) jetzt bzw. 24 / 168 "
        "Kerzen davor — nur untereinander vergleichen, z. B. oi > oi_24 × 1.1 = 10 % mehr Positionen.\n"
        "h4_close / h4_ema20 / h4_ema50 / h4_ema200 / h4_rsi14 / h4_atr: dieselben Werte der zuletzt "
        "FERTIGEN 4h-Kerze — in 15m-, 30m- und 1h-Regeln: 4h zeigt die Richtung, die kleine Kerze "
        "den Einstieg (z. B. "
        "close > h4_ema50 und h4_ema20 > h4_ema50).\n"
        "Stop = Schluss − stop_atr × atr, Ziel = Schluss + rr × Risiko.\n"
        f"Chance/Risiko muss NACH Gebühren mindestens {trading.min_rr} sein: rr = {trading.min_rr} handelt "
        f"deshalb nie — nimm rr ≥ {float(trading.min_rr) + 0.2:g}.\n\n"
        + "Bisherige Regeln (nicht wiederholen, such etwas Anderes):\n"
        f"{seen}\n\n"
        "Wichtig: wenige, begründete Regeln mit marktlogischer Idee, keine Feinabstimmung von Zahlen."
    )


class SetupLab:
    """One research round: Claude → rules → learning part → the best one, once, on the test part."""

    def __init__(
        self,
        db: Any,
        *,
        cfg: Callable[[], PlaybookConfig],
        trading: Callable[[], TradingConfig],
        ask: Callable[[str, Callable[[], bool]], str],
        fetch: Download = download,
        clock: Clock = system_clock,
        hour: int = 11,
        cache: Path | None = None,
    ) -> None:
        self._cache = cache
        self._db = db
        self._cfg = cfg
        self._trading = trading
        self._ask = ask
        self._fetch = fetch
        self._clock = clock
        self.hour = hour
        self._running = threading.Lock()
        db.script(_SCHEMA)
        with db.transaction() as conn:  # Codex r1: check + add under one write lock (Ace + a script at once)
            if "asked_at" not in {r["name"] for r in conn.execute("PRAGMA table_info(setup_lab_rounds)")}:
                # '' = not asked yet, a time = asked; NULL = a round of older code (unknown: always counts)
                conn.execute("ALTER TABLE setup_lab_rounds ADD COLUMN asked_at TEXT")

    def tests_so_far(self) -> int:
        rows = self._db.query("SELECT COUNT(*) AS n FROM setup_lab_rules WHERE state != 'lern'")
        return PRIOR_TESTS + int(rows[0]["n"])

    def next_asked(self) -> datetime | None:
        """When Noah's „Such neue Setups“ may run again; None = now (22.11.: „läuft“ while locked)."""
        now = self._clock()
        rows = self._db.query(_LAST_COUNTED, (to_wire(now - STALE),))
        if not rows or not rows[0]["last"]:
            return None
        at = from_wire(rows[0]["last"]) + EVERY_ASKED
        return at if at > now else None

    def _claim(self, every: timedelta) -> int | None:
        """A new round, or None while the last one is too recent (a failed round counts: Abo time). A dead
        round (``STALE``) is marked „abgebrochen“ first; one that never asked Claude no longer counts."""
        now = self._clock()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE setup_lab_rounds SET state='abgebrochen', finished_at=?, note=? "
                "WHERE state='running' AND started_at < ?",
                (to_wire(now), "abgebrochen (PC aus oder abgestürzt)", to_wire(now - STALE)),
            )
            row = conn.execute(_LAST_COUNTED, (to_wire(now - STALE),)).fetchone()
            if row["last"] and now - from_wire(row["last"]) < every:
                return None
            cursor = conn.execute(
                "INSERT INTO setup_lab_rounds (started_at, state, asked_at) VALUES (?, 'running', '')",
                (to_wire(now),),
            )
            return int(cursor.lastrowid)

    def _asking(self, round_id: int) -> None:
        """Book the Claude question — only while the round is still ours (Codex r1: a round that stalled past
        ``STALE`` may have been declared dead and replaced; it must not ask Claude as well)."""
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE setup_lab_rounds SET asked_at=? WHERE id=? AND state='running' AND asked_at=''",
                (to_wire(self._clock()), round_id),
            )
            if cursor.rowcount != 1:
                raise TradingError("Setup-Forscher: Runde galt als abgebrochen — Claude nicht gefragt.")

    def _finish(self, round_id: int, state: str, note: str) -> None:
        with self._db.transaction() as conn:  # a replaced round that never asked stays „abgebrochen“
            conn.execute(
                "UPDATE setup_lab_rounds SET finished_at=?, state=?, note=? "
                "WHERE id=? AND (state='running' OR asked_at != '')",
                (to_wire(self._clock()), state, note[:300], round_id),
            )

    def run_day(self, go: Callable[[], bool] = lambda: True) -> list[str] | None:
        """The clock's round (``BrainClock``): at most one a week."""
        return self.run(go, EVERY)

    def run(self, go: Callable[[], bool], every: timedelta = EVERY_ASKED) -> list[str] | None:
        if not self._running.acquire(blocking=False):
            return None
        try:
            round_id = self._claim(every)
            if round_id is None:
                return []
            try:
                note = self._round(go, round_id)
            except Exception as exc:
                self._finish(round_id, "failed", str(exc))
                raise
            self._finish(round_id, "done", note)
            return [note]
        finally:
            self._running.release()

    def _tried(self) -> list[dict[str, Any]]:
        """What a prompt may show: the rule and its LEARNING numbers, never the state or the test part."""
        rows = self._db.query(
            "SELECT rule, learn FROM setup_lab_rules ORDER BY created_at DESC LIMIT ?", (SHOWN_RULES,)
        )
        out = []
        for row in rows:
            rule = json.loads(row["rule"])
            rule.pop("name", None)
            rule.pop("why", None)
            out.append({"rule": json.dumps(rule, sort_keys=True), "learn": row["learn"]})
        return out

    def _store(self, rule: Rule, made_under: str, learn: dict[str, Any], note: str = "") -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO setup_lab_rules"
                " (id, name, why, rule, state, fingerprint, learn, note, created_at)"
                " VALUES (?,?,?,?,'lern',?,?,?,?)",
                (rule.id, rule.name, rule.why, json.dumps(asdict(rule), sort_keys=True), made_under,
                 json.dumps(learn, sort_keys=True), note, to_wire(self._clock())),
            )  # fmt: skip

    def _learn_until(self, cut: datetime) -> datetime:
        """The boundary of the first round, for good: what lies behind it never reaches a prompt."""
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO setup_lab_meta (key, value) VALUES ('learn_until', ?)", (to_wire(cut),)
            )
            row = conn.execute("SELECT value FROM setup_lab_meta WHERE key='learn_until'").fetchone()
        return from_wire(row["value"])

    def _round(self, go: Callable[[], bool], round_id: int) -> str:
        if self.tests_so_far() >= LOOK_BUDGET:
            return "Test-Budget verbraucht: neue Regeln bräuchten frische Daten."
        cfg, trading = self._cfg(), self._trading()
        # the candles first: no Claude time when the market data is not there
        preps, _ranges, newest_cut = load_history(
            cfg, trading, fetch=self._fetch, clock=self._clock, allowed=go,
            warmup_hours=WARMUP + EXTRA_WARMUP, positioning=True, cache=self._cache,
        )  # fmt: skip
        cut = self._learn_until(newest_cut)
        self._asking(round_id)  # from here the round costs Abo time: it counts even if it dies
        rules = parse_rules(self._ask(prompt(cfg, trading, self._tried()), go))
        earlier = [row["rule"] for row in self._db.query("SELECT rule FROM setup_lab_rules")]
        known = {rule_from_json(text).id for text in earlier}
        rules = [r for r in rules if r.id not in known]
        if not rules:
            return "keine neue gültige Regel."
        made_under, risk = fingerprint(cfg, trading), float(trading.risk_pct)
        # every rule this round may simulate, the older ones of the dedupe below too (a round of 1h rules
        # crashed on an older 4h rule: its candles were never built)
        everyone = [*rules, *(rule_from_json(text) for text in earlier)]
        fine = self._fine(cfg, trading, go) if any(rule.fine for rule in everyone) else None
        by_tf = _by_timeframe(preps, everyone, fine)
        learning = {tf: {s: _learning(p, cut) for s, p in tf_preps.items()} for tf, tf_preps in by_tf.items()}

        def behaviour(rule: Rule) -> tuple[list[SimTrade], str]:
            if not go():
                raise TradingError("Setup-Forscher abgebrochen.")
            detector = Detector(rule, learning.get("4h"))
            trades = in_sample(simulate(learning[rule.tf], rule.setup, cfg, trading, detector), cut)
            return trades, _behaviour(trades)

        results: dict[str, tuple[Rule, dict[str, Any]]] = {}  # by behaviour: one look per way of trading
        for rule in rules:
            trades, kind = behaviour(rule)
            part = stats(trades, risk)
            problem = learn_problem(part)
            self._store(rule, made_under, part, problem or "")
            if problem is None:
                results.setdefault(kind, (rule, part))
        if results:  # the older rules on TODAY's candles: the window moved since they were stored
            for text in earlier:
                results.pop(behaviour(rule_from_json(text))[1], None)
        if not results or not go():
            return f"{len(rules)} Regeln geprüft, keine besteht den Lern-Teil."
        rule, learn = max(results.values(), key=lambda item: item[1]["expectancy_r"])
        return self._final_test(rule, preps, learn, cut, cfg, trading, len(rules), fine, round_id=round_id)

    def _fine(
        self, cfg: PlaybookConfig, trading: TradingConfig, go: Callable[[], bool]
    ) -> dict[str, Prepared]:
        """Two years of 15-minute candles (~75 pages per market) — only when a short rule is in play."""
        return load_history(
            cfg, trading, fetch=self._fetch, clock=self._clock, allowed=go,
            warmup_hours=FINE_WARMUP, positioning=True, interval="15m", cache=self._cache,
        )[0]  # fmt: skip

    def _final_test(
        self,
        rule: Rule,
        preps: dict[str, Prepared],
        learn: dict[str, Any],
        cut: datetime,
        cfg: PlaybookConfig,
        trading: TradingConfig,
        checked: int,
        fine: dict[str, Prepared] | None = None,
        *,
        round_id: int,
    ) -> str:
        """The one look at the test part: booked before any test candle is touched. A crash after this
        line leaves the look counted and the rule used up, never a second try. Round ownership, the budget
        and the booking are ONE transaction (Codex 37.16): a round that stalled, was declared dead and then
        resumed, or a second round racing it, can never take look 140 of 139."""
        with self._db.transaction() as conn:
            ours = conn.execute(
                "SELECT 1 FROM setup_lab_rounds WHERE id=? AND state='running'", (round_id,)
            ).fetchone()
            if ours is None:
                raise TradingError("Setup-Forscher: Runde galt als abgebrochen — kein Test-Blick.")
            used = conn.execute("SELECT COUNT(*) FROM setup_lab_rules WHERE state != 'lern'").fetchone()[0]
            if PRIOR_TESTS + int(used) >= LOOK_BUDGET:
                raise TradingError("Test-Budget verbraucht: neue Regeln bräuchten frische Daten.")
            taken = conn.execute(
                "UPDATE setup_lab_rules SET state='im_test' WHERE id=? AND state='lern'", (rule.id,)
            ).rowcount
        if taken != 1:
            raise TradingError("Diese Regel hatte ihren Test schon.")
        tests = self.tests_so_far()
        by_tf = _by_timeframe(preps, [rule], fine)
        part = out_of_sample(simulate(by_tf[rule.tf], rule.setup, cfg, trading,
                                      Detector(rule, by_tf.get("4h"))), cut)  # fmt: skip
        result = stats(part, float(trading.risk_pct))
        why = judge(learn, result, cfg)
        needed, reached = required_t(len(part)), t_value(part)
        if reached < needed:
            why.append(f"Zufall nicht ausgeschlossen (t {reached:.2f} < {needed:.2f}, Blick {tests})")
        state = "durchgefallen" if why else "bestanden"
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE setup_lab_rules SET state=?, test=?, note=? WHERE id=? AND state='im_test'",
                (state, json.dumps(result, sort_keys=True), "; ".join(why)[:300], rule.id),
            )
        if why:
            return f"{checked} Regeln geprüft, die beste fiel im Test durch."
        return f"Regel „{rule.name}“ hat bestanden und läuft jetzt auf Paper."

    def passed(self, made_under: str) -> list[Rule]:
        """Rules that may trade paper: passed under exactly today's rules (fingerprint), no others."""
        rows = self._db.query(
            "SELECT rule FROM setup_lab_rules WHERE state='bestanden' AND fingerprint=?", (made_under,)
        )
        return [rule_from_json(r["rule"]) for r in rows]

    def items(self, made_under: str) -> list[dict[str, Any]]:
        """The lab in the trading window. Numbers stay here: trading content is ``sensitive``."""
        rows = self._db.query(
            "SELECT * FROM setup_lab_rules WHERE state != 'lern' ORDER BY created_at DESC LIMIT 6"
        )
        total = self._db.query("SELECT COUNT(*) AS n FROM setup_lab_rules")[0]["n"]
        last = self._db.query("SELECT started_at, state, note FROM setup_lab_rounds ORDER BY id DESC LIMIT 1")
        detail = f"{total} Regeln geprüft, {self.tests_so_far()} von {LOOK_BUDGET} Test-Blicken verbraucht"
        if last:
            state = last[0]["state"]
            if state == "running":  # a dead one (PC off/crash) is marked only by the next claim
                dead = from_wire(last[0]["started_at"]) < self._clock() - STALE
                state = "abgebrochen (PC aus oder abgestürzt)" if dead else "läuft"
            detail += f"\nLetzte Runde {last[0]['started_at'][:10]}: {last[0]['note'] or state}"
        items = [
            {
                "id": "setup-lab",
                "title": "Setup-Forscher (nur Paper)",
                "detail": detail[:500],
                "chip": {"label": "Forschung", "tone": "neutral"},
            }
        ]
        for row in rows:
            test = json.loads(row["test"] or "{}")
            on = row["state"] == "bestanden" and row["fingerprint"] == made_under
            exp = test.get("expectancy_r")
            items.append(
                {
                    "id": f"lab-{row['id']}",
                    "title": f"Regel {row['name']}"[:200],
                    "detail": (
                        f"{row['why']}\nTest: {test.get('trades', 0)} Trades · PF {pf_text(test)} · "
                        + ("unklar" if exp is None else f"{exp:+.2f} R/Trade")
                        + (f"\n{row['note']}" if row["note"] else "")
                    )[:500],
                    "chip": {
                        "label": "handelt Paper" if on else row["state"],
                        "tone": "ok" if on else "neutral",
                    },
                }
            )
        return items
