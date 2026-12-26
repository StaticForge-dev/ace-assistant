"""M6h acceptance (PLAN): replay of a REAL CPI release — US CPI y/y, 2026-09-11 08:30 New York.

The calendar row (forecast 3.4 %, previous 3.4 %) is the public calendar record of that day; the BLS
answer and the Binance 1-minute candles were recorded once, live, through Ace's own adapters
(``fixtures/cpi_2026_09_11.json``). The test replays them offline: T−60 briefing with consensus, previous and
the sample size → T+0 official value → T+60 reactions in the calibration log. Ace has no CPI history yet, so
the honest answer is "unklar" — direction words only after the validation passes (tested in
``test_macro_radar.py``)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from ace_core import macro_radar
from ace_core.event_study import load_methodology
from ace_core.macro import Fetched, MacroConfig, MacroStore, parse_calendar
from ace_core.macro_radar import MacroRadar
from ace_core.macro_t0 import alert_text, spoken_t0
from ace_core.official import SourceError, fetch_official
from ace_core.prices import binance_closes
from ace_kernel.db import Database

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "cpi_2026_09_11.json").read_text("utf-8"))
AT = datetime(2026, 9, 11, 12, 30, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _btc_and_eth_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """These scenarios were written (and recorded) for BTC + ETH; EUR/USD runs through the same code
    (test_official.py::test_binance_window_and_symbols)."""
    monkeypatch.setattr(macro_radar, "BINANCE_SYMBOLS", {"BTC": "BTCUSDT", "ETH": "ETHUSDT"})


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def recorded(url: str, **_: Any) -> bytes:
    if url not in FIXTURE["answers"]:
        raise SourceError(f"nicht aufgezeichnet: {url}")
    return FIXTURE["answers"][url].encode("utf-8")


def replay(fetch: Any = recorded) -> tuple[Database, MacroRadar, Clock, MacroStore]:
    clock = Clock(AT - timedelta(minutes=60))
    db = Database()
    store = MacroStore(db)
    feed = parse_calendar(json.dumps([FIXTURE["calendar_row"]]).encode())
    store.save("https://nfs.faireconomy.media/ff_calendar_thisweek.json", Fetched(events=feed), now=clock.now,
               max_backoff=timedelta(1))  # fmt: skip
    radar = MacroRadar(
        db,
        MacroConfig(),
        load_methodology("v1"),
        clock=clock,
        official=lambda family, at, **keys: fetch_official(family, at, fetch=fetch, **keys),
        prices=lambda asset, start, end: binance_closes(asset, start, end, fetch=fetch),
    )
    return db, radar, clock, store


def test_replay_of_the_real_cpi_release() -> None:
    db, radar, clock, store = replay()
    events = tuple(store.events(AT - timedelta(minutes=1), AT + timedelta(minutes=1)))
    warning = alert_text(radar)(events, MacroConfig(), now=clock.now)
    assert "CPI y/y (Prognose 3,4 %, Vorwert 3,4 %)" in warning
    assert "unklar" in warning and "0 brauchbare Fälle" in warning  # sample size said, no direction words
    assert "keine neuen Positionen von 14:15 bis 14:30 Uhr" in warning
    frozen = radar.scenario(events[0].id, "BTC", 30)
    assert frozen is not None and frozen.frozen_at < AT and not frozen.validated and frozen.n == 0
    # T+0: the official BLS value of that day
    clock.now = AT + timedelta(minutes=1)
    radar.tick()
    release = radar.releases_at(AT)[0]
    assert release.state == "ok" and release.source == "BLS" and release.actual is not None
    assert release.actual.value == 3.4
    said = spoken_t0(tuple(radar.releases_at(AT)), MacroConfig(), now=clock.now, radar=radar)
    assert said.startswith("Laut BLS: Verbraucherpreise zum Vorjahr 3,4 %, wie erwartet.")
    assert "unklar" in said
    # T+60: real reactions from the recorded candles, logged as unclear predictions (never a "hit")
    clock.now = AT + timedelta(minutes=62)
    radar.tick()
    rows = {(r["asset"], r["horizon"]): r for r in db.query("SELECT * FROM macro_calibration")}
    assert set(rows) == {(a, h) for a in ("BTC", "ETH") for h in (5, 30, 60)}
    assert all(r["predicted"] == "unclear" and r["hit"] is None and r["closed_at"] for r in rows.values())
    assert rows[("BTC", 30)]["ret"] > 0.01  # BTC rose ~1.2 % in the 30 min after that release
    assert radar.calibration("us_cpi_yy")["closed"] == 6


def test_replay_without_the_source_is_not_available_never_a_guess() -> None:
    def down(url: str, **_: Any) -> bytes:
        raise SourceError("BLS nicht erreichbar")

    db, radar, clock, _ = replay(fetch=down)
    clock.now = AT + timedelta(minutes=1)
    radar.tick()
    release = radar.releases_at(AT)[0]
    assert release.actual is None and release.state != "ok"


def test_the_t60_briefing_names_the_real_positioning() -> None:
    from ace_core.macro_t0 import positioning_sentence

    _, radar, clock, store = replay()
    events = tuple(store.events(AT - timedelta(minutes=1), AT + timedelta(minutes=1)))
    context = {"funding": "0.0001", "oi_usd": "5234000000"}
    warning = alert_text(radar, positioning=lambda: context)(events, MacroConfig(), now=clock.now)
    assert "Positionierung BTC laut Bybit: Funding +0,010 %, offene Positionen 5,2 Mrd. Dollar." in warning
    assert positioning_sentence({}) == "" and positioning_sentence({"funding": "nan"}) == ""
    for garbage in (
        {"funding": True},
        {"funding": False},
        {"oi_usd": 5},
        {"funding": "inf"},
        {"funding": "2"},
        {"funding": "0.00_01"},
        {"funding": " 0.0001"},
        {"oi_usd": "1e9"},
        {"funding": "０.０００１"},  # fullwidth digits
    ):
        assert positioning_sentence(garbage) == "", garbage  # never a fabricated reading

    def broken() -> dict[str, str]:
        raise RuntimeError("Bybit down")

    assert "Prognose 3,4 %" in alert_text(radar, positioning=broken)(events, MacroConfig(), now=clock.now)


def test_market_context_drops_api_values_that_are_not_plain_decimals() -> None:
    """Codex M6h round 6: the production path (Market.context → alert_text) never repairs odd input."""
    from ace_core.trading import Market

    def bybit(funding: Any, oi: Any) -> Market:
        body = {"result": {"list": [{"fundingRate": funding, "openInterestValue": oi}]}}
        return Market(fetch=lambda url, **_: json.dumps(body).encode())

    _, radar, clock, store = replay()
    events = tuple(store.events(AT - timedelta(minutes=1), AT + timedelta(minutes=1)))
    good = bybit("0.0001", "5234000000")
    assert good.context("BTC/USDT") == {"funding": "0.0001", "oi_usd": "5234000000"}
    warning = alert_text(radar, positioning=lambda: good.context("BTC/USDT"))(
        events, MacroConfig(), now=clock.now
    )
    assert "Funding +0,010 %, offene Positionen 5,2 Mrd. Dollar." in warning
    for garbage in ("0.00_01", " 0.0001", "0.0001\n", "０.０００１", "1e-4", "NaN", 0.0001, True, None):
        market = bybit(garbage, garbage)
        assert market.context("BTC/USDT") == {}, garbage
        text = alert_text(radar, positioning=lambda m=market: m.context("BTC/USDT"))(
            events, MacroConfig(), now=clock.now
        )
        assert "Positionierung" not in text and "Prognose 3,4 %" in text, garbage
    # one bad field drops only itself
    assert bybit("0.0001", "1e9").context("BTC/USDT") == {"funding": "0.0001"}
