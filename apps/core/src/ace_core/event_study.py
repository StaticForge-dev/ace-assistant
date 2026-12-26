"""Event study for the Makro-Radar (PLAN §14, M6h; methodology ``methodology/v1.yaml``).

Pure computation — no network, no clock, no database: the same inputs always give the same answer, so a
statement like "historisch fiel BTC danach in 7 von 10 Fällen" can be recomputed and checked.

* **Surprise** z = (actual − consensus) / sample standard deviation of the PRIOR surprises of this event type
  (only earlier releases — nothing from the future leaks in). Too few prior surprises, or none that differ →
  no z; the case is counted, not guessed.
* **Buckets** below (z < −b) · inline (|z| ≤ b) · above (z > b).
* **Reaction** = last 1-minute close before the release → close after +5/+30/+60 minutes. A missing candle is
  a missing reaction — never interpolated.
* **Validation**: the older 70 % learn the median reaction per bucket, the newer 30 % test it (sign match =
  hit). Direction words ("wahrscheinlich runter") only when n, n_test and the test hit rate all pass —
  otherwise "unklar". Everything excluded is counted and shown.
"""

from __future__ import annotations

import math
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

METHODOLOGY_DIR = Path(__file__).parent / "methodology"
BUCKETS = ("below", "inline", "above")

MISSING_FIGURES = "ohne Konsens oder Ist-Wert"
CROWDED = "anderer wichtiger Termin in der Nähe"
NO_Z = "zu wenig Vorgeschichte für die Überraschung"
NO_PRICE = "ohne Kursdaten"


@dataclass(frozen=True)
class Methodology:
    version: str
    min_prior_surprises: int
    bucket_z: float
    horizons: tuple[int, ...]
    exclude_window: timedelta
    train_share: float
    min_n: int
    min_test_n: int
    min_test_hit_rate: float
    min_bucket_n: int


def load_methodology(version: str = "v1") -> Methodology:
    """The shipped methodology file. It is code, not user config: anything missing or out of range raises —
    a study never runs on guessed parameters."""
    if not re.fullmatch(r"v\d{1,3}", version):
        raise ValueError(f"unbekannte Methodik {version!r}")
    data = yaml.safe_load((METHODOLOGY_DIR / f"{version}.yaml").read_text("utf-8"))
    if not isinstance(data, dict) or data.get("version") != version:
        raise ValueError(f"Methodik {version}: Datei passt nicht")

    def number(key: str, low: float, high: float) -> float:
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
            raise ValueError(f"Methodik {version}: {key} fehlt")
        if not low <= value <= high:
            raise ValueError(f"Methodik {version}: {key} außerhalb {low}–{high}")
        return float(value)

    horizons = data.get("horizons_minutes")
    if (
        not isinstance(horizons, list)
        or not horizons
        or not all(isinstance(h, int) and not isinstance(h, bool) and 1 <= h <= 24 * 60 for h in horizons)
    ):
        raise ValueError(f"Methodik {version}: horizons_minutes")
    return Methodology(
        version=version,
        min_prior_surprises=int(number("min_prior_surprises", 2, 1000)),
        bucket_z=number("bucket_z", 0.0, 10.0),
        horizons=tuple(sorted(set(horizons))),
        exclude_window=timedelta(minutes=number("exclude_window_minutes", 0, 24 * 60)),
        train_share=number("train_share", 0.1, 0.9),
        min_n=int(number("min_n", 1, 100_000)),
        min_test_n=int(number("min_test_n", 1, 100_000)),
        min_test_hit_rate=number("min_test_hit_rate", 0.5, 1.0),
        min_bucket_n=int(number("min_bucket_n", 1, 100_000)),
    )


# --- figures --------------------------------------------------------------------------------------

_FIGURE = re.compile(r"^(?P<num>[+-]?(?:\d+(?:\.\d+)?|\.\d+))\s?(?P<unit>%|K|M|B|T)?$")


@dataclass(frozen=True)
class Figure:
    value: float
    unit: str  # "", "%", "K", "M", "B", "T"


def parse_figure(text: str | None) -> Figure | None:
    """Forex Factory's figure text ("0.3%", "-0.2%", "215K", "4.50%", "1.2M") → number + unit. Anything else
    ("<0.1%", "", "n/a", thousands separators) → None: a figure that has to be guessed is no figure."""
    if not isinstance(text, str):
        return None
    match = _FIGURE.match(text.strip())
    if match is None:
        return None
    value = float(match["num"])
    return Figure(value, match["unit"] or "") if math.isfinite(value) else None


def surprise(consensus: str | None, actual: Figure | None) -> float | None:
    """Actual − consensus, only when both exist and are in the same unit (a "%" consensus against a "K" actual
    is a mapping error, not a surprise)."""
    expected = parse_figure(consensus)
    if expected is None or actual is None or expected.unit != actual.unit:
        return None
    return actual.value - expected.value


# --- surprise → bucket ----------------------------------------------------------------------------


def surprise_scale(prior: Sequence[float], m: Methodology) -> float | None:
    """Sample standard deviation of the prior surprises — None when there are too few, or all are equal."""
    if len(prior) < m.min_prior_surprises:
        return None
    scale = statistics.stdev(prior)
    return scale if scale > 0 and math.isfinite(scale) else None


def bucket_of(z: float, m: Methodology) -> str:
    if z < -m.bucket_z:
        return "below"
    if z > m.bucket_z:
        return "above"
    return "inline"


# --- reactions ------------------------------------------------------------------------------------


def reaction(
    closes: Mapping[datetime, float], released_at: datetime, horizon_minutes: int
) -> tuple[float, float, float] | None:
    """(reference, later, return) from 1-minute closes keyed by the candle's OPEN time (UTC, whole minutes).

    Reference = the candle that opened one minute before the release (it closes right before it); later = the
    candle that closes at release + horizon. Both must exist — a gap is a missing reaction, never filled."""
    # 14:30:00 and 14:30:20 alike: the 14:29 candle is the last one that closes before the release
    start = released_at.replace(second=0, microsecond=0)
    ref = closes.get(start - timedelta(minutes=1))
    later = closes.get(start + timedelta(minutes=horizon_minutes - 1))
    if ref is None or later is None or not (ref > 0 and math.isfinite(ref) and math.isfinite(later)):
        return None
    return ref, later, later / ref - 1.0


def crowded(at: datetime, family: str, others: Iterable[tuple[datetime, str]], window: timedelta) -> bool:
    """Another high-impact release within ±window. Parts of the SAME release (CPI m/m, Core CPI, CPI y/y are
    one BLS publication) share a family and never crowd each other."""
    return any(key != family and abs(moment - at) <= window for moment, key in others)


# --- the study ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One past release of one event type, for one asset and horizon."""

    event_id: str
    released_at: datetime
    surprise: float | None  # actual − consensus (same unit), None when either is missing
    ret: float | None  # reaction as a fraction (0.01 = +1 %), None when prices are missing
    crowded: bool = False


@dataclass(frozen=True)
class BucketStats:
    n: int
    median: float | None
    hit_rate: float | None  # share of cases whose sign matches the median's sign (in-sample, for display)


@dataclass(frozen=True)
class Study:
    version: str
    n: int  # usable cases
    excluded: dict[str, int]
    buckets: dict[str, BucketStats]
    n_train: int
    n_test: int  # test cases that had a prediction
    test_hits: int
    validated: bool
    #: learned from the training part only — what a prediction may be based on
    train: dict[str, BucketStats] = field(default_factory=dict)
    #: scale for classifying the NEXT release (all surprises so far), None = not measurable yet
    scale: float | None = None

    @property
    def test_hit_rate(self) -> float | None:
        return self.test_hits / self.n_test if self.n_test else None

    def direction(self, bucket: str, m: Methodology) -> str | None:
        """ "up" / "down" for a bucket — only when the whole study passed validation and the bucket itself has
        enough training cases with a non-zero median. None means: say "unklar"."""
        if not self.validated:
            return None
        learned = self.train.get(bucket)
        if learned is None or learned.n < m.min_bucket_n or not learned.median:
            return None
        return "up" if learned.median > 0 else "down"


def _sign(value: float) -> int:
    return (value > 0) - (value < 0)


def _stats(returns: list[float]) -> BucketStats:
    if not returns:
        return BucketStats(0, None, None)
    median = statistics.median(returns)
    hits = sum(1 for r in returns if _sign(r) != 0 and _sign(r) == _sign(median))
    return BucketStats(len(returns), median, hits / len(returns))


def run_study(cases: Iterable[Case], m: Methodology) -> Study:
    ordered = sorted(cases, key=lambda c: (c.released_at, c.event_id))
    excluded = {MISSING_FIGURES: 0, CROWDED: 0, NO_Z: 0, NO_PRICE: 0}
    prior: list[float] = []
    usable: list[tuple[str, float]] = []  # (bucket, return), oldest first
    for case in ordered:
        if case.surprise is None or not math.isfinite(case.surprise):
            excluded[MISSING_FIGURES] += 1
            continue
        scale = surprise_scale(prior, m)
        prior.append(case.surprise)  # the surprise history does not depend on prices or crowding
        if case.crowded:
            excluded[CROWDED] += 1
        elif scale is None:
            excluded[NO_Z] += 1
        elif case.ret is None or not math.isfinite(case.ret):
            excluded[NO_PRICE] += 1
        else:
            usable.append((bucket_of(case.surprise / scale, m), case.ret))

    n_train = math.floor(len(usable) * m.train_share)
    train_part, test_part = usable[:n_train], usable[n_train:]
    train = {b: _stats([r for k, r in train_part if k == b]) for b in BUCKETS}
    hits = predicted = 0
    for bucket, ret in test_part:
        learned = train[bucket]
        if learned.n < m.min_bucket_n or not learned.median:
            continue  # no prediction for this bucket — not counted as a hit or a miss
        predicted += 1
        hits += 1 if _sign(ret) == _sign(learned.median) else 0
    validated = (
        len(usable) >= m.min_n
        and predicted >= m.min_test_n
        and hits / predicted >= m.min_test_hit_rate  # predicted ≥ min_test_n ≥ 1 here
    )
    return Study(
        version=m.version,
        n=len(usable),
        excluded={k: v for k, v in excluded.items() if v},
        buckets={b: _stats([r for k, r in usable if k == b]) for b in BUCKETS},
        n_train=n_train,
        n_test=predicted,
        test_hits=hits,
        validated=validated,
        train=train,
        scale=surprise_scale(prior, m),
    )
