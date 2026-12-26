"""Makro-Radar in the HUD (PLAN §14 „T+0 … + Live-Chart-Fenster“, „T+60 … Ace zeigt seine eigene
Trefferquote je Event-Typ“).

* ``record_window`` — Ace's own record per release type from the calibration log: predictions logged,
  scored, hits, the hit rate — a rate only from ``MIN_SCORED`` scored cases on, below that the honest
  „zu wenig Fälle“. Unclear predictions, late and crowded releases are counted, never scored (methodology).
* ``reaction_window`` — the minutes around the newest official release: BTC and ETH from 30 minutes before
  to 60 minutes after (or now), as the change against the last 1-minute close BEFORE the release (the
  methodology's reference price). Public Binance candles; a missing source is said, a gap stays a gap —
  nothing is drawn that did not happen.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .official import RELEASE_TYPES
from .prices import ASSET_LABELS, BINANCE_SYMBOLS

MIN_SCORED = 5  # below this a hit rate says nothing (like the methodology's min_test_n)
BEFORE_MIN = 30
AFTER_MIN = 60
CHART_ASSETS = ("BTC", "ETH")
_LABEL = {t.key: t.label for t in RELEASE_TYPES}
FAMILY_WORDS = {
    "cpi": "bls_cpi", "inflation": "bls_cpi", "verbraucherpreise": "bls_cpi",
    "nfp": "bls_jobs", "arbeitsmarkt": "bls_jobs", "jobs": "bls_jobs", "arbeitslos": "bls_jobs",
    "fomc": "fomc", "fed": "fomc", "zinsentscheid": "fomc", "leitzins": "fomc",
    "pce": "bea_pce", "bip": "bea_gdp", "gdp": "bea_gdp", "ezb": "ecb",
}  # fmt: skip


def record_window(radar: Any) -> dict[str, Any]:
    rows = []
    total = {"logged": 0, "directional": 0, "hits": 0, "unclear": 0, "late": 0, "excluded": 0}
    for kind in RELEASE_TYPES:
        stats = radar.calibration(kind.key)
        if not stats["logged"]:
            continue
        for key in total:
            total[key] += stats[key]
        rows.append(_row(kind.label, stats))
    if rows:
        rows.append(_row("Alle zusammen", total))
    return {
        "id": "app-macrorecord",
        "type": "table",
        "title": "Aces Makro-Trefferquote (eigene Prognosen, T+60)",
        "workspace": "trading",
        "monitor": "os",
        "data": {
            "columns": [
                {"key": "event", "label": "Termin-Art"},
                {"key": "logged", "label": "Prognosen", "numeric": True},
                {"key": "scored", "label": "mit Richtung", "numeric": True},
                {"key": "hits", "label": "Treffer", "numeric": True},
                {"key": "rate", "label": "Trefferquote"},
                {"key": "unclear", "label": "„unklar“", "numeric": True},
                {"key": "skipped", "label": "verspätet/überlagert", "numeric": True},
            ],
            "rows": rows,
            "empty_text": "Noch keine eigene Prognose ausgewertet — die erste kommt 60 Minuten nach "
            "einem wichtigen "
            "US-Termin mit offiziellem Wert.",
        },
        "actions": [SHOW_WEEK, {"id": "refresh", "label_de": "Aktualisieren"}],
    }


#: the record window's button to the weekly study (``show:macroweek``)
SHOW_WEEK = {"id": "show:macroweek", "label_de": "Wochen-Studie"}
WEEK_HORIZON = 60  # the horizon Ace's own forecasts are scored at (T+60)
_BERLIN = ZoneInfo("Europe/Berlin")


def week_start(now: datetime) -> datetime:
    """Monday 00:00 Berlin of ``now``'s week, as an aware datetime."""
    local = now.astimezone(_BERLIN)
    monday = local.date() - timedelta(days=local.weekday())
    return datetime(monday.year, monday.month, monday.day, tzinfo=_BERLIN)


def week_window(radar: Any, now: datetime) -> dict[str, Any]:
    """PLAN §14 „Wöchentlich neu berechnet“ (plan-audit 1.101): the event study of every release type, as it
    stood at this week's Monday 00:00 (Berlin) next to the week before. Nothing is stored: the study is
    deterministic over the history strictly before that moment, so both weeks are recomputed exactly."""
    this_week = week_start(now)
    last_week = this_week - timedelta(days=7)
    m = radar.methodology
    rows = []
    for kind in RELEASE_TYPES:
        for asset in BINANCE_SYMBOLS:  # BTC, ETH and EUR/USD
            now_study = radar.study(kind.key, asset, WEEK_HORIZON, before=this_week)
            if not now_study.n:
                continue
            before = radar.study(kind.key, asset, WEEK_HORIZON, before=last_week)
            rows.append(
                [
                    f"{kind.label} · {ASSET_LABELS.get(asset, asset)}"[:200],
                    now_study.n,
                    now_study.n_test,
                    _test_rate(now_study, m),
                    # the counts too: a rate only compares with its sample size (Codex r1)
                    f"{_test_rate(before, m)} · {before.n} Fälle / {before.n_test} Test" if before.n else "—",
                    "ja" if now_study.validated else "nein — Ace sagt „unklar“",
                ]
            )
    return {
        "id": "app-macroweek",
        "type": "table",
        "title": f"Makro-Event-Studie — Stand Montag {this_week:%d.%m.} (T+{WEEK_HORIZON}, wöchentlich neu)",
        "workspace": "trading",
        "monitor": "os",
        "data": {
            "columns": [
                {"key": "event", "label": "Termin-Art · Coin"},
                {"key": "n", "label": "Fälle", "numeric": True},
                {"key": "n_test", "label": "Test-Fälle", "numeric": True},
                {"key": "rate", "label": "Test-Trefferquote"},
                {"key": "before", "label": "Vorwoche"},
                {"key": "direction", "label": "Richtung erlaubt"},
            ],
            "rows": rows,
            "empty_text": "Noch keine auswertbaren Termine (Konsens + Ist-Wert + Kurse) — Ace sammelt sie "
            "ab dem Start.",
        },
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }


def _test_rate(study: Any, m: Any) -> str:
    """Out-of-sample hit rate (the newer 30 %), only from the methodology's minimum of test cases on."""
    if study.n_test < m.min_test_n:
        return f"zu wenig Fälle ({study.n_test})"
    return f"{round(100 * study.test_hits / study.n_test)} %"


def _row(label: str, stats: dict[str, int]) -> list[Any]:
    scored, hits = stats["directional"], stats["hits"]
    rate = f"{round(100 * hits / scored)} %" if scored >= MIN_SCORED else f"zu wenig Fälle ({scored})"
    return [
        label[:200],
        stats["logged"],
        scored,
        hits,
        rate,
        stats["unclear"],
        stats["late"] + stats["excluded"],
    ]


def reaction_window(
    release: Any, now: datetime, prices: Callable[[str, datetime, datetime], Any | None]
) -> dict[str, Any]:
    """BTC/ETH in % against the last close before the release, minute by minute. ``prices(asset, start, end)``
    → ``PriceWindow | None`` (``ace_core.prices.binance_closes``)."""
    label = _LABEL.get(release.type_key, release.type_key)
    start = release.at - timedelta(minutes=BEFORE_MIN)
    end = min(release.at + timedelta(minutes=AFTER_MIN), now.replace(second=0, microsecond=0))
    minutes = [start + timedelta(minutes=i) for i in range(int((end - start) / timedelta(minutes=1)))]
    series, missing = [], []
    for asset in CHART_ASSETS:
        try:
            window = prices(asset, start, end) if minutes else None
        except Exception:  # noqa: BLE001 — a source that fails is said, not drawn
            window = None
        closes = getattr(window, "closes", None) or {}
        before = [m for m in closes if m < release.at]
        if not closes or not before:
            missing.append(asset)
            continue
        reference = closes[max(before)]
        values = [round(100 * (closes[m] / reference - 1), 3) if m in closes else None for m in minutes]
        series.append({"name": f"{asset} in %", "values": values, "highlight": asset == "BTC"})
    actual = f"{release.actual.value} {release.actual.unit}".strip() if release.actual is not None else "–"
    title = f"{label}: {actual} (Prognose {release.consensus or '–'}) — BTC/ETH ±Minuten"
    if not series:
        return {
            "id": "app-macroreaction",
            "type": "stats",
            "title": title[:200],
            "workspace": "trading",
            "monitor": "os",
            "data": {
                "figures": [
                    {
                        "label": "Kursreaktion",
                        "value": None,
                        "state": "warn",
                        "reason": "Kurse oder Referenzkurs vor dem Termin nicht verfügbar",
                    }
                ]
            },  # fmt: skip
            "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
        }
    note = f" — ohne {', '.join(missing)}: keine Kurse" if missing else ""
    return {
        "id": "app-macroreaction",
        "type": "chart",
        "title": (title + note)[:200],
        "workspace": "trading",
        "monitor": "os",
        "data": {
            "kind": "line",
            "categories": [int((m - release.at) / timedelta(minutes=1)) for m in minutes],
            "x_label": "Minuten zum Termin (0 = Veröffentlichung)",
            "y_label": "Änderung zum letzten Kurs davor",
            "unit": "%",
            "series": series,
        },
        "actions": [{"id": "refresh", "label_de": "Aktualisieren"}],
    }


def complete(window: dict[str, Any], release: Any) -> bool:
    """The chart holds the whole hour for every asset: a chart (not the „nicht verfügbar“ note), every asset
    drawn, the last minute of the hour present in each series."""
    data = window.get("data") or {}
    if window.get("type") != "chart" or len(data.get("series") or ()) != len(CHART_ASSETS):
        return False
    categories = data.get("categories") or []
    if not categories or categories[-1] < AFTER_MIN - 1:
        return False
    return all(series["values"] and series["values"][-1] is not None for series in data["series"])
