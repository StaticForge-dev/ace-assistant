"""Makro-Radar second part (PLAN §14, M6h): register → consensus before → T+0 official value → prediction
written down before the reaction → T+60 reactions → calibration. Everything offline, with a fake clock."""

from __future__ import annotations

import contextlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from ace_core import macro_radar
from ace_core.event_study import Case, Figure, load_methodology, run_study
from ace_core.macro import Fetched, MacroConfig, MacroStore, parse_calendar
from ace_core.macro_radar import DAILY_BUDGET, OFFICIAL_DEADLINE, PRICE_ATTEMPTS, MacroRadar
from ace_core.official import Result
from ace_core.prices import PriceWindow
from ace_kernel.clock import to_wire
from ace_kernel.db import Database

URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
CPI_AT = datetime(2026, 9, 11, 12, 30, tzinfo=UTC)  # Friday 08:30 New York
M = load_methodology("v1")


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


def raw(title: str, when: datetime, *, country: str = "USD", impact: str = "High", forecast: str = "0.3%"):  # noqa: ANN201
    return {"title": title, "country": country, "date": when.isoformat(), "impact": impact,
            "forecast": forecast, "previous": "0.2%"}  # fmt: skip


CPI_WEEK = [
    raw("CPI m/m", CPI_AT),
    raw("Core CPI m/m", CPI_AT),
    raw("CPI y/y", CPI_AT, forecast="3.3%"),
]


class Official:
    def __init__(self, *results: Result | Exception) -> None:
        self.results = list(results)
        self.calls: list[tuple[str, datetime]] = []

    def __call__(self, family: str, at: datetime, **_keys: str | None) -> Result:
        self.calls.append((family, at))
        answer = self.results.pop(0) if self.results else Result("not_yet")
        if isinstance(answer, Exception):
            raise answer
        return answer


class Prices:
    def __init__(self, *answers: dict[datetime, float] | None) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, datetime, datetime]] = []

    def __call__(self, asset: str, start: datetime, end: datetime) -> PriceWindow | None:
        self.calls.append((asset, start, end))
        closes = self.answers.pop(0) if self.answers else None
        return None if closes is None else PriceWindow(closes, "[]", "https://x/klines", f"{asset}USDT")


CPI_OK = Result(
    "ok",
    {"us_cpi_mm": Figure(0.4, "%"), "us_core_cpi_mm": Figure(0.3, "%"), "us_cpi_yy": Figure(3.4, "%")},
    "2026-08",
    "BLS",
    "https://api.bls.gov/publicAPI/v1/timeseries/data/",
    "{}",
)


def setup(rows: list[dict[str, object]], *, now: datetime, official=None, prices=None):  # noqa: ANN001, ANN201
    db = Database()
    store = MacroStore(db)
    store.save(
        URL, Fetched(events=parse_calendar(json.dumps(rows).encode())), now=now, max_backoff=timedelta(1)
    )
    clock = Clock(now)
    radar = MacroRadar(
        db, MacroConfig(), M, clock=clock, official=official or Official(), prices=prices or Prices()
    )
    return db, radar, clock


def states(radar: MacroRadar) -> dict[str, str]:
    return {r.type_key: r.state for r in radar.releases_at(CPI_AT)}


# --- register + consensus ---------------------------------------------------------------------------


def test_consensus_is_snapshotted_only_in_the_hour_before() -> None:
    db, radar, clock = setup(CPI_WEEK, now=CPI_AT - timedelta(minutes=90))
    assert radar.register() == 3
    assert not db.query("SELECT 1 FROM macro_scenarios")
    clock.now = CPI_AT - timedelta(minutes=30)
    assert radar.register() == 0  # already registered
    assert len(db.query("SELECT DISTINCT event_id FROM macro_scenarios WHERE confirmed_at IS NOT NULL")) == 3


def test_unknown_titles_are_not_registered() -> None:
    _, radar, _ = setup([raw("Retail Sales m/m", CPI_AT)], now=CPI_AT - timedelta(hours=1))
    assert radar.register() == 0


def test_a_withdrawn_release_is_not_asked_for_and_comes_back_with_the_feed() -> None:
    db, radar, clock = setup(CPI_WEEK, now=CPI_AT - timedelta(minutes=30))
    radar.register()
    store = MacroStore(db)
    store.save(URL, Fetched(events=parse_calendar(json.dumps(CPI_WEEK[1:]).encode())), now=clock.now,
               max_backoff=timedelta(1))  # fmt: skip
    radar.register()
    assert states(radar)["us_cpi_mm"] == "withdrawn"
    store.save(URL, Fetched(events=parse_calendar(json.dumps(CPI_WEEK).encode())), now=clock.now,
               max_backoff=timedelta(1))  # fmt: skip
    radar.register()
    assert states(radar)["us_cpi_mm"] == "pending"


# --- T+0 --------------------------------------------------------------------------------------------


def test_nothing_is_asked_before_the_release_time() -> None:
    official = Official(CPI_OK)
    _, radar, clock = setup(CPI_WEEK, now=CPI_AT - timedelta(minutes=30), official=official)
    radar.tick()
    clock.now = CPI_AT - timedelta(seconds=1)
    radar.tick()
    assert official.calls == []


def test_one_request_per_publication_and_the_consensus_from_before() -> None:
    official = Official(CPI_OK)
    _, radar, clock = setup(CPI_WEEK, now=CPI_AT - timedelta(minutes=30), official=official)
    radar.tick()  # snapshot at T-30
    clock.now = CPI_AT + timedelta(seconds=20)
    radar.tick()
    assert official.calls == [("bls_cpi", CPI_AT)]  # three types, one BLS query
    releases = {r.type_key: r for r in radar.releases_at(CPI_AT)}
    cpi = releases["us_cpi_mm"]
    assert (cpi.state, cpi.actual, cpi.consensus, cpi.previous) == ("ok", Figure(0.4, "%"), "0.3%", "0.2%")
    assert releases["us_cpi_yy"].consensus == "3.3%"
    assert cpi.source == "BLS" and cpi.period == "2026-08"
    # the T+0 chart takes the newest release with an official value — never one before its time
    newest = radar.latest_official(clock.now)
    assert newest is not None and newest.at == CPI_AT and newest.state == "ok"
    assert radar.latest_official(CPI_AT - timedelta(minutes=1)) is None


def test_not_yet_backs_off_and_the_rest_comes_later() -> None:
    partial = Result("ok", {"us_cpi_mm": Figure(0.4, "%")}, "2026-08", "BLS")
    official = Official(Result("not_yet"), partial, CPI_OK)
    _, radar, clock = setup(CPI_WEEK, now=CPI_AT, official=official)
    radar.tick()
    assert states(radar) == {"us_core_cpi_mm": "pending", "us_cpi_mm": "pending", "us_cpi_yy": "pending"}
    radar.tick()  # the next attempt is a minute away — not now
    assert len(official.calls) == 1
    clock.now += timedelta(minutes=1)
    radar.tick()
    assert states(radar) == {"us_core_cpi_mm": "pending", "us_cpi_mm": "ok", "us_cpi_yy": "pending"}
    clock.now += timedelta(minutes=1)
    radar.tick()
    assert set(states(radar).values()) == {"ok"}
    assert len(official.calls) == 3


def test_a_value_in_the_wrong_unit_is_not_taken() -> None:
    wrong = Result("ok", {"us_cpi_mm": Figure(0.4, "K")}, "2026-08", "BLS")
    _, radar, _ = setup(CPI_WEEK, now=CPI_AT, official=Official(wrong))
    radar.tick()
    assert states(radar)["us_cpi_mm"] == "pending"


def test_too_late_or_without_adapter_is_not_available() -> None:
    rows = [*CPI_WEEK, raw("Unemployment Claims", CPI_AT + timedelta(days=1), forecast="220K")]
    official = Official()
    _, radar, clock = setup(rows, now=CPI_AT, official=official)
    radar.tick()
    clock.now = CPI_AT + OFFICIAL_DEADLINE
    radar.tick()
    assert set(states(radar).values()) == {"unavailable"}
    assert "nicht rechtzeitig" in radar.releases_at(CPI_AT)[0].detail
    clock.now = CPI_AT + timedelta(days=1)
    calls = len(official.calls)
    radar.tick()
    pce = radar.releases_at(CPI_AT + timedelta(days=1))[0]
    assert (pce.state, pce.detail) == ("unavailable", "keine offizielle Quelle angebunden")
    assert len(official.calls) == calls  # never asked anywhere else


def test_the_daily_budget_of_a_source_is_kept() -> None:
    rows = [raw("CPI m/m", CPI_AT + timedelta(minutes=i)) for i in range(DAILY_BUDGET["BLS"] + 3)]
    official = Official()
    _, radar, clock = setup(rows, now=CPI_AT + timedelta(minutes=30), official=official)
    radar.tick()  # at most MAX_PER_TICK (20) requests per round …
    radar.tick()  # … the next round finds the budget used up
    assert len(official.calls) == DAILY_BUDGET["BLS"]
    waiting = [
        r
        for t in range(len(rows))
        for r in radar.releases_at(CPI_AT + timedelta(minutes=t))
        if r.detail == "Tageslimit der Quelle erreicht"
    ]
    assert len(waiting) == 3


def test_a_broken_adapter_is_a_detail_not_a_crash() -> None:
    _, radar, _ = setup(CPI_WEEK, now=CPI_AT, official=Official(RuntimeError("boom")))
    radar.tick()
    assert radar.releases_at(CPI_AT)[0].detail == "Fehler (RuntimeError)"


def test_the_kill_switch_stops_before_any_request() -> None:
    official = Official(CPI_OK)
    _, radar, _ = setup(CPI_WEEK, now=CPI_AT, official=official)
    radar.tick(allowed=lambda: False)
    assert official.calls == []


def test_crowding_counts_other_publications_only() -> None:
    rows = [
        *CPI_WEEK,
        raw("Retail Sales m/m", CPI_AT + timedelta(minutes=20)),
        raw("x", CPI_AT, impact="Low"),
    ]
    _, radar, _ = setup(rows, now=CPI_AT, official=Official(CPI_OK))
    radar.tick()
    assert all(r.state == "ok" for r in radar.releases_at(CPI_AT))
    db_rows = radar._db.query("SELECT crowded FROM macro_releases")  # noqa: SLF001
    assert {r["crowded"] for r in db_rows} == {1}
    _, alone, _ = setup(CPI_WEEK, now=CPI_AT, official=Official(CPI_OK))
    alone.tick()
    assert {r["crowded"] for r in alone._db.query("SELECT crowded FROM macro_releases")} == {0}  # noqa: SLF001


# --- prediction, prices, calibration ------------------------------------------------------------------


def history(
    db: Database, n: int, *, falls_after_hot: bool = True, prefix: str = "h", shift: timedelta = timedelta()
) -> None:
    """``n`` earlier CPI releases with their BTC reactions: hot prints (above consensus) and cool ones
    alternate after three warm-up months; hot → BTC falls, cool → BTC rises."""
    first = CPI_AT - timedelta(days=31 * (n + 4)) + shift
    gaps = [0.1, -0.1, 0.0] + [0.3 if i % 2 == 0 else -0.3 for i in range(n)]
    for i, gap in enumerate(gaps):
        at = first + timedelta(days=31 * i)
        db.query(
            "INSERT INTO macro_releases (event_id, type_key, family, at, state, consensus, value, unit,"
            " next_at) VALUES (?,?,?,?,'ok','0.3%',?,'%',?)",
            (f"{prefix}{i}", "us_cpi_mm", "bls_cpi", to_wire(at), round(0.3 + gap, 3), to_wire(at)),
        )
        ret = (-0.004 if gap > 0 else 0.004) if falls_after_hot else 0.004
        for horizon in (5, 30, 60):
            db.query(
                "INSERT INTO macro_reactions (at, asset, horizon, ref, price, ret) VALUES (?,?,?,1,1,?)",
                (to_wire(at), "BTC", horizon, ret),
            )


def closes_around(at: datetime, *, change: float) -> dict[datetime, float]:
    return {at + timedelta(minutes=m): 100.0 * (1 + change if m >= 0 else 1) for m in range(-2, 61)}


def test_the_prediction_is_written_before_the_reaction_and_closed_after() -> None:
    hot = Result("ok", {"us_cpi_mm": Figure(0.6, "%")}, "2026-08", "BLS")
    prices = Prices(closes_around(CPI_AT, change=0.01), closes_around(CPI_AT, change=0.01))
    db, radar, clock = setup(
        CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=30), official=Official(hot), prices=prices
    )
    history(db, 20)
    radar.tick()
    clock.now = CPI_AT
    radar.tick()
    logged = {(r["asset"], r["horizon"]): r for r in db.query("SELECT * FROM macro_calibration")}
    btc = logged[("BTC", 30)]
    assert (btc["bucket"], btc["predicted"], btc["late"]) == ("above", "down", 0)
    frozen = radar.scenario(radar.releases_at(CPI_AT)[0].event_id, "BTC", 30)
    assert frozen is not None and frozen.validated and frozen.n == 20
    assert frozen.frozen_at == CPI_AT - timedelta(minutes=30)  # before the release, not at T+0
    assert btc["ret"] is None and btc["closed_at"] is None  # nothing known about the reaction yet
    assert logged[("ETH", 30)]["predicted"] == "unclear"  # no ETH history: no words
    # prices only after the last horizon has closed
    clock.now = CPI_AT + timedelta(minutes=61)
    radar.tick()
    assert prices.calls == []
    clock.now = CPI_AT + timedelta(minutes=62)
    radar.tick()
    assert {c[0] for c in prices.calls} == {"BTC", "ETH"}
    btc = db.query("SELECT * FROM macro_calibration WHERE asset='BTC' AND horizon=30")[0]
    assert btc["ret"] > 0 and btc["hit"] == 0  # predicted down, went up: an honest miss
    eth = db.query("SELECT * FROM macro_calibration WHERE asset='ETH' AND horizon=30")[0]
    assert eth["closed_at"] and eth["hit"] is None  # "unclear" is never a hit
    record = radar.calibration("us_cpi_mm")
    assert record == {
        "logged": 6,
        "closed": 6,
        "directional": 3,
        "hits": 0,
        "unclear": 3,
        "late": 0,
        "excluded": 0,
    }


def test_the_study_never_sees_the_release_itself() -> None:
    db, radar, clock = setup(CPI_WEEK[:1], now=CPI_AT, official=Official(CPI_OK))
    history(db, 20)
    before = radar.study("us_cpi_mm", "BTC", 30, before=CPI_AT)
    radar.tick()
    assert radar.study("us_cpi_mm", "BTC", 30, before=CPI_AT) == before
    assert radar.study("us_cpi_mm", "BTC", 30).excluded != before.excluded  # the new one has no price yet


def test_missing_prices_are_retried_then_given_up() -> None:
    prices = Prices()
    _, radar, clock = setup(CPI_WEEK[:1], now=CPI_AT, official=Official(CPI_OK), prices=prices)
    radar.tick()
    clock.now = CPI_AT + timedelta(minutes=62)
    for _ in range(PRICE_ATTEMPTS + 1):
        radar.tick()
        clock.now += timedelta(hours=3)
    assert len(prices.calls) == 2 * PRICE_ATTEMPTS  # BTC and ETH, each up to the limit
    jobs = radar._db.query("SELECT state FROM macro_price_jobs")  # noqa: SLF001
    assert {j["state"] for j in jobs} == {"missing"}


def test_a_gap_in_the_candles_is_a_missing_reaction() -> None:
    gappy = closes_around(CPI_AT, change=0.01)
    del gappy[CPI_AT + timedelta(minutes=29)]
    prices = Prices(gappy, gappy)
    db, radar, clock = setup(CPI_WEEK[:1], now=CPI_AT, official=Official(CPI_OK), prices=prices)
    radar.tick()
    clock.now = CPI_AT + timedelta(minutes=62)
    radar.tick()
    rows = {r["horizon"]: r["ret"] for r in db.query("SELECT * FROM macro_reactions WHERE asset='BTC'")}
    assert rows[30] is None and rows[5] is not None and rows[60] is not None


def test_a_late_actual_is_logged_but_never_scored_for_passed_horizons() -> None:
    hot = Result("ok", {"us_cpi_mm": Figure(0.6, "%")}, "2026-08", "BLS")
    prices = Prices(closes_around(CPI_AT, change=-0.01), closes_around(CPI_AT, change=-0.01))
    db, radar, clock = setup(
        CPI_WEEK[:1],
        now=CPI_AT - timedelta(minutes=30),
        prices=prices,
        official=Official(Result("not_yet"), hot),
    )
    history(db, 20)
    radar.tick()  # frozen at T-30
    clock.now = CPI_AT
    radar.tick()  # not yet
    clock.now = CPI_AT + timedelta(minutes=40)
    radar.tick()  # the value arrives at T+40: 5 and 30 minutes are over
    late = {r["horizon"]: r["late"] for r in db.query("SELECT * FROM macro_calibration WHERE asset='BTC'")}
    assert late == {5: 1, 30: 1, 60: 0}
    clock.now = CPI_AT + timedelta(minutes=62)
    radar.tick()
    scored = {r["horizon"]: r["hit"] for r in db.query("SELECT * FROM macro_calibration WHERE asset='BTC'")}
    assert scored == {5: None, 30: None, 60: 1}  # predicted down, it fell — but only 60 min counts
    assert radar.calibration()["late"] == 4  # BTC and ETH, 5 and 30 minutes


def test_without_a_frozen_scenario_there_is_no_forecast() -> None:
    db, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT, official=Official(CPI_OK))
    history(db, 20)
    radar.tick()  # Ace was not running before the release: nothing was frozen
    words = {r["predicted"] for r in db.query("SELECT predicted FROM macro_calibration")}
    assert words == {"no_forecast"}


def test_value_predictions_and_price_jobs_are_one_transaction(monkeypatch) -> None:  # noqa: ANN001
    official = Official(CPI_OK, CPI_OK)
    db, radar, clock = setup(CPI_WEEK, now=CPI_AT, official=official)
    real = radar._log_predictions  # noqa: SLF001
    crashed: list[str] = []

    def crash_once(conn, release, now):  # noqa: ANN001, ANN202
        if not crashed:
            crashed.append(release.event_id)
            raise RuntimeError("Absturz mitten im Speichern")
        return real(conn, release, now)

    monkeypatch.setattr(radar, "_log_predictions", crash_once)
    with contextlib.suppress(RuntimeError):
        radar.tick()
    assert set(states(radar).values()) == {"pending"}  # nothing half-done survived
    assert not db.query("SELECT 1 FROM macro_calibration")
    assert not db.query("SELECT 1 FROM macro_price_jobs")
    clock.now += timedelta(minutes=5)  # lease over, next attempt due
    radar.tick()
    assert set(states(radar).values()) == {"ok"}
    assert len(db.query("SELECT 1 FROM macro_calibration")) == 3 * 2 * 3


def test_a_reserved_publication_is_not_asked_twice_and_a_stale_answer_is_ignored() -> None:
    _, radar, clock = setup(CPI_WEEK, now=CPI_AT)
    radar.register()
    first = radar.reserve_official()
    assert first is not None
    clock.now += timedelta(minutes=1)  # next attempt time has come, but the lease still runs
    assert radar.reserve_official() is None
    clock.now += timedelta(minutes=3)  # lease over: taken over
    second = radar.reserve_official()
    assert second is not None and second[2] != first[2]
    family, at, stale = first
    assert radar.store_official(family, at, stale, CPI_OK) == []  # the old caller's answer is ignored
    assert len(radar.store_official(family, at, second[2], CPI_OK)) == 3


def test_a_stop_uses_up_neither_attempts_nor_budget() -> None:
    official = Official(CPI_OK)
    db, radar, _ = setup(CPI_WEEK, now=CPI_AT, official=official)
    radar.tick(allowed=lambda: False)
    assert official.calls == []
    assert not db.query("SELECT 1 FROM macro_budget")
    assert {r["attempts"] for r in db.query("SELECT attempts FROM macro_releases")} == {0}


def test_a_part_arriving_after_the_prices_is_closed_at_once() -> None:
    first = Result("ok", {"us_cpi_mm": Figure(0.4, "%")}, "2026-08", "BLS")
    rest = Result("ok", {"us_core_cpi_mm": Figure(0.3, "%")}, "2026-08", "BLS")
    prices = Prices(closes_around(CPI_AT, change=0.01), closes_around(CPI_AT, change=0.01))
    db, radar, clock = setup(CPI_WEEK[:2], now=CPI_AT, official=Official(first), prices=prices)
    radar.tick()
    clock.now = CPI_AT + timedelta(minutes=62)
    radar._official = Official()  # noqa: SLF001 — the core part is still missing …
    radar.tick()  # … while the prices for the release time come in
    radar._official = Official(rest)  # noqa: SLF001
    clock.now = CPI_AT + timedelta(minutes=70)
    radar.tick()  # the core part only now
    rows = db.query("SELECT closed_at, outcome FROM macro_calibration")
    assert len(rows) == 12 and all(r["closed_at"] and r["outcome"] == "ok" for r in rows)


def test_exhausted_prices_close_the_rows_as_missing() -> None:
    db, radar, clock = setup(CPI_WEEK[:1], now=CPI_AT, official=Official(CPI_OK), prices=Prices())
    radar.tick()
    clock.now = CPI_AT + timedelta(minutes=62)
    for _ in range(PRICE_ATTEMPTS + 1):
        radar.tick()
        clock.now += timedelta(hours=3)
    rows = db.query("SELECT outcome, hit, closed_at FROM macro_calibration")
    assert rows and all(r["closed_at"] and r["outcome"] == "missing" and r["hit"] is None for r in rows)


def test_the_study_counts_unavailable_releases_but_not_pending_or_withdrawn_ones() -> None:
    db, radar, _ = setup([], now=CPI_AT)
    for i, state in enumerate(["ok", "unavailable", "unavailable", "pending", "withdrawn"]):
        at = CPI_AT - timedelta(days=40 - i)
        db.query(
            "INSERT INTO macro_releases (event_id, type_key, family, at, state, consensus, value, unit,"
            " next_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                f"x{i}",
                "us_cpi_mm",
                "bls_cpi",
                to_wire(at),
                state,
                "0.3%",
                0.4 if state == "ok" else None,
                "%",
                to_wire(at),
            ),
        )
    study = radar.study("us_cpi_mm", "BTC", 30)
    assert study.excluded == {
        "ohne Konsens oder Ist-Wert": 2,
        "zu wenig Vorgeschichte für die Überraschung": 1,
    }


def test_parts_of_the_jobs_report_and_the_fomc_day_do_not_crowd_each_other() -> None:
    nfp_at = CPI_AT - timedelta(days=7)
    fomc_at = CPI_AT + timedelta(days=5)
    rows = [
        raw("Non-Farm Employment Change", nfp_at, forecast="98K"),
        raw("Average Hourly Earnings m/m", nfp_at),
        raw("Unemployment Rate", nfp_at, forecast="4.1%"),
        raw("Federal Funds Rate", fomc_at, forecast="4.00%"),
        raw("FOMC Statement", fomc_at),
        raw("FOMC Press Conference", fomc_at + timedelta(minutes=30)),
    ]
    nfp = Result("ok", {"us_nfp": Figure(162.0, "K"), "us_unemployment": Figure(4.1, "%")}, "2026-08", "BLS")
    fed = Result("ok", {"us_fed_rate": Figure(4.0, "%")}, "2026-09-16", "Fed")
    db, radar, clock = setup(rows, now=nfp_at, official=Official(nfp))
    radar.tick()
    radar._official = Official(fed)  # noqa: SLF001
    clock.now = fomc_at
    radar.tick()
    ok = db.query("SELECT crowded FROM macro_releases WHERE state='ok'")
    assert len(ok) == 3 and {r["crowded"] for r in ok} == {0}


def test_revisions_are_archived_and_the_first_value_stays() -> None:
    aug = Result("ok", {"us_nfp": Figure(22.0, "K")}, "2026-08", "BLS", "u", "raw-aug")
    sep = Result(
        "ok",
        {"us_nfp": Figure(119.0, "K")},
        "2026-09",
        "BLS",
        "u",
        "raw-sep",
        revisions={"2026-08": {"us_nfp": Figure(-4.0, "K")}},
    )
    first_at = datetime(2026, 9, 4, 12, 30, tzinfo=UTC)
    second_at = datetime(2026, 10, 2, 12, 30, tzinfo=UTC)
    db, radar, clock = setup(
        [raw("Non-Farm Employment Change", first_at, forecast="75K")], now=first_at, official=Official(aug)
    )
    radar.tick()
    later = [raw("Non-Farm Employment Change", second_at, forecast="50K")]
    MacroStore(db).save(
        URL,
        Fetched(events=parse_calendar(json.dumps(later).encode())),
        now=second_at,
        max_backoff=timedelta(1),
    )
    radar._official = Official(sep)  # noqa: SLF001
    clock.now = second_at
    radar.tick()
    august = radar.releases_at(first_at)[0]
    assert august.actual == Figure(22.0, "K")  # the study keeps the first print
    seen = db.query(
        "SELECT kind, value, raw FROM macro_observations WHERE event_id=? ORDER BY seen_at",
        (august.event_id,),
    )
    assert [(r["kind"], r["value"], r["raw"]) for r in seen] == [
        ("first", 22.0, "raw-aug"),
        ("revision", -4.0, "raw-sep"),
    ]


def test_a_frozen_scenario_can_be_reproduced_from_its_own_cases() -> None:
    db, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=30))
    history(db, 20)
    radar.register()
    row = db.query("SELECT * FROM macro_scenarios WHERE asset='BTC' AND horizon=30")[0]
    cases = [
        Case(e, datetime.fromisoformat(t.replace("Z", "+00:00")), s, r, bool(c))
        for e, t, s, r, c in json.loads(row["cases"])
    ]
    again = run_study(cases, M)
    assert json.loads(row["study"])["test_hits"] == again.test_hits
    assert row["n"] == again.n and bool(row["validated"]) == again.validated
    # more history later changes nothing about what was frozen
    history(db, 3, prefix="more", shift=timedelta(days=1))
    radar.register()
    frozen = db.query("SELECT study FROM macro_scenarios WHERE asset='BTC' AND horizon=30")[0]
    assert frozen["study"] == row["study"]


def test_an_old_radar_schema_is_kept_aside_and_the_new_one_works() -> None:
    db = Database()
    MacroStore(db)
    db.script(
        "CREATE TABLE macro_calibration (event_id TEXT, asset TEXT, horizon INTEGER, predicted TEXT NOT NULL,"
        " n INTEGER NOT NULL, validated INTEGER NOT NULL, PRIMARY KEY (event_id, asset, horizon));"
        "INSERT INTO macro_calibration VALUES ('old', 'BTC', 30, 'down', 20, 1);"
        "CREATE TABLE macro_releases (event_id TEXT PRIMARY KEY, type_key TEXT, at TEXT);"
        "CREATE INDEX macro_releases_type ON macro_releases (type_key, at);"
    )
    clock = Clock(CPI_AT)
    radar = MacroRadar(db, MacroConfig(), M, clock=clock, official=Official(CPI_OK), prices=Prices())
    legacy = db.query("SELECT * FROM macro_calibration_legacy_v1")
    assert [(r["event_id"], r["predicted"]) for r in legacy] == [("old", "down")]  # kept, never read
    assert radar.calibration() == {
        "logged": 0, "closed": 0, "directional": 0, "hits": 0, "unclear": 0, "late": 0, "excluded": 0
    }  # fmt: skip
    MacroRadar(db, MacroConfig(), M, clock=clock)  # a second start changes nothing
    assert db.query("SELECT version FROM macro_radar_schema")[0]["version"] == 4
    indexes = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "macro_releases_type_v4" in indexes  # the live table has its index


class JumpingClock(Clock):
    """Before the release on the first reads, after it from then on — like a wait for the database lock or a
    long computation across T+0."""

    def __init__(self, before: datetime, after: datetime, reads_before: int) -> None:
        super().__init__(before)
        self.after, self.left = after, reads_before

    def __call__(self) -> datetime:
        if self.left > 0:
            self.left -= 1
            return self.now
        return self.after


def test_a_freeze_computed_across_the_release_is_dropped() -> None:
    db, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(seconds=1))
    history(db, 20)
    radar._clock = JumpingClock(CPI_AT - timedelta(seconds=1), CPI_AT + timedelta(seconds=1), 1)  # noqa: SLF001
    radar.register()
    assert not db.query("SELECT 1 FROM macro_scenarios")  # computed across the release: nothing stored


def test_a_freeze_committed_across_the_release_is_never_confirmed() -> None:
    db, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(seconds=1))
    history(db, 20)
    # registration + computing before the release, the confirmation after it (a slow commit)
    radar._clock = JumpingClock(CPI_AT - timedelta(seconds=1), CPI_AT + timedelta(seconds=1), 2)  # noqa: SLF001
    radar.register()
    rows = db.query("SELECT confirmed_at FROM macro_scenarios")
    assert rows and all(r["confirmed_at"] is None for r in rows)  # stored, but never usable
    event = radar.releases_at(CPI_AT)[0].event_id
    assert radar.scenario(event, "BTC", 30) is None


def test_a_later_part_is_found_even_with_a_small_exclusion_window() -> None:
    fomc_at = CPI_AT + timedelta(days=5)
    rows = [
        raw("Federal Funds Rate", fomc_at, forecast="4.00%"),
        raw("FOMC Press Conference", fomc_at + timedelta(minutes=45)),
        raw("Retail Sales m/m", fomc_at + timedelta(minutes=20)),  # another publication, outside 15 min
    ]
    fed = Result("ok", {"us_fed_rate": Figure(4.0, "%")}, "2026-09-16", "Fed")
    db, radar, _ = setup(rows, now=fomc_at, official=Official(fed))
    radar._m = replace(M, exclude_window=timedelta(minutes=15))  # noqa: SLF001
    radar.tick()
    release = radar.releases_at(fomc_at)[0]
    assert (release.crowded, release.companion_after) == (False, 45.0)
    assert [release.crowded_for(h) for h in (5, 30, 60)] == [False, False, True]


def test_predictions_bucket_with_the_frozen_threshold() -> None:
    hot = Result("ok", {"us_cpi_mm": Figure(0.6, "%")}, "2026-08", "BLS")
    db, radar, clock = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=30), official=Official(hot))
    history(db, 20)
    radar.register()  # frozen with bucket_z 0.5
    radar._m = replace(M, bucket_z=50.0)  # noqa: SLF001 — someone changes the methodology later
    clock.now = CPI_AT
    radar.tick()
    row = db.query("SELECT bucket, predicted FROM macro_calibration WHERE asset='BTC' AND horizon=30")[0]
    assert (row["bucket"], row["predicted"]) == ("above", "down")  # not "inline" under the new threshold
    frozen = radar.scenario(radar.releases_at(CPI_AT)[0].event_id, "BTC", 30)
    assert frozen is not None and frozen.bucket_z == 0.5 and frozen.methodology["version"] == "v1"


def test_the_press_conference_only_crowds_the_horizons_that_reach_it() -> None:
    fomc_at = CPI_AT + timedelta(days=5)
    rows = [
        raw("Federal Funds Rate", fomc_at, forecast="4.00%"),
        raw("FOMC Statement", fomc_at),
        raw("FOMC Press Conference", fomc_at + timedelta(minutes=30)),
    ]
    fed = Result("ok", {"us_fed_rate": Figure(4.0, "%")}, "2026-09-16", "Fed")
    db, radar, _ = setup(rows, now=fomc_at, official=Official(fed))
    radar.tick()
    release = radar.releases_at(fomc_at)[0]
    assert (release.crowded, release.companion_after) == (False, 30.0)
    assert [release.crowded_for(h) for h in (5, 30, 60)] == [False, False, True]
    excluded = {
        r["horizon"]: r["excluded"] for r in db.query("SELECT * FROM macro_calibration WHERE asset='BTC'")
    }
    assert excluded == {5: None, 30: None, 60: "anderer wichtiger Termin in der Nähe"}


def test_crowded_releases_are_never_scored_in_the_calibration() -> None:
    rows = [raw("CPI m/m", CPI_AT), raw("Retail Sales m/m", CPI_AT)]
    prices = Prices(closes_around(CPI_AT, change=-0.01), closes_around(CPI_AT, change=-0.01))
    hot = Result("ok", {"us_cpi_mm": Figure(0.6, "%")}, "2026-08", "BLS")
    db, radar, clock = setup(rows, now=CPI_AT - timedelta(minutes=30), official=Official(hot), prices=prices)
    history(db, 20)
    radar.tick()
    clock.now = CPI_AT
    radar.tick()
    clock.now = CPI_AT + timedelta(minutes=62)
    radar.tick()
    record = radar.calibration()
    assert record["excluded"] == 6 and record["directional"] == 0 and record["closed"] == 6
    assert {r["outcome"] for r in db.query("SELECT outcome FROM macro_calibration")} == {"excluded"}


def test_both_earlier_months_are_revised() -> None:
    at1 = datetime(2026, 8, 7, 12, 30, tzinfo=UTC)
    at2 = datetime(2026, 9, 4, 12, 30, tzinfo=UTC)
    at3 = datetime(2026, 10, 2, 12, 30, tzinfo=UTC)
    first = Official(Result("ok", {"us_nfp": Figure(73.0, "K")}, "2026-07", "BLS"))
    db, radar, clock = setup(
        [raw("Non-Farm Employment Change", at1, forecast="75K")], now=at1, official=first
    )
    radar.tick()
    later = [
        (at2, 22.0, {"2026-07": {"us_nfp": Figure(79.0, "K")}}),
        (at3, 119.0, {"2026-08": {"us_nfp": Figure(-4.0, "K")}, "2026-07": {"us_nfp": Figure(83.0, "K")}}),
    ]
    for at, value, revisions in later:
        feed = [raw("Non-Farm Employment Change", at, forecast="50K")]
        fetched = Fetched(events=parse_calendar(json.dumps(feed).encode()))
        MacroStore(db).save(URL, fetched, now=at, max_backoff=timedelta(1))
        period = f"{at.year}-{at.month - 1:02d}"
        answer = Result("ok", {"us_nfp": Figure(value, "K")}, period, "BLS", revisions=revisions)
        radar._official = Official(answer)  # noqa: SLF001
        clock.now = at
        radar.tick()
    july = radar.releases_at(at1)[0]
    seen = db.query(
        "SELECT value FROM macro_observations WHERE event_id=? ORDER BY seen_at", (july.event_id,)
    )
    assert [r["value"] for r in seen] == [73.0, 79.0, 83.0]  # first print, first revision, second revision
    assert july.actual == Figure(73.0, "K")


def test_without_a_bea_key_pce_is_not_available_and_never_asked() -> None:
    official = Official()
    _, radar, _ = setup([raw("Core PCE Price Index m/m", CPI_AT)], now=CPI_AT, official=official)
    radar.tick()
    release = radar.releases_at(CPI_AT)[0]
    assert (release.state, release.detail) == ("unavailable", "kein BEA-Key in .env")
    assert official.calls == []


def test_with_a_bea_key_pce_is_asked_at_bea() -> None:
    official = Official(Result("ok", {"us_core_pce_mm": Figure(0.2, "%")}, "2026-08", "BEA"))
    db, radar, clock = setup([raw("Core PCE Price Index m/m", CPI_AT)], now=CPI_AT, official=official)
    radar._bea_key = lambda: "k"  # noqa: SLF001
    radar.tick()
    assert official.calls == [("bea_pce", CPI_AT)]
    assert radar.releases_at(CPI_AT)[0].actual == Figure(0.2, "%")


def test_latest_official_keeps_to_the_asked_publication() -> None:
    official = Official(CPI_OK)
    _, radar, clock = setup(CPI_WEEK, now=CPI_AT - timedelta(minutes=30), official=official)
    radar.tick()
    clock.now = CPI_AT + timedelta(seconds=20)
    radar.tick()
    assert radar.latest_official(clock.now, "bls_cpi") is not None
    assert radar.latest_official(clock.now, "bls_jobs") is None  # never CPI in place of NFP


def test_with_the_real_assets_eur_usdt_gets_its_own_jobs_and_scores(monkeypatch: pytest.MonkeyPatch) -> None:
    """The production mapping (BTC, ETH, EUR/USDT): every asset gets its own prediction rows and one price
    request per window — EUR/USDT stored as EUR/USDT, never as EUR/USD (Codex 2026-10-29)."""
    from ace_core.prices import BINANCE_SYMBOLS

    monkeypatch.setattr(macro_radar, "BINANCE_SYMBOLS", BINANCE_SYMBOLS)
    hot = Result("ok", {"us_cpi_mm": Figure(0.6, "%")}, "2026-08", "BLS")
    prices = Prices(*(closes_around(CPI_AT, change=0.01) for _ in BINANCE_SYMBOLS))
    db, radar, clock = setup(
        CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=30), official=Official(hot), prices=prices
    )
    radar.tick()
    clock.now = CPI_AT
    radar.tick()
    clock.now = CPI_AT + timedelta(minutes=62)
    radar.tick()
    assert sorted(c[0] for c in prices.calls) == ["BTC", "ETH", "EURUSDT"]  # one request each, no retries
    rows = {(r["asset"], r["horizon"]) for r in db.query("SELECT asset, horizon FROM macro_calibration")}
    assert rows == {(a, h) for a in ("BTC", "ETH", "EURUSDT") for h in (5, 30, 60)}
    assert not db.query("SELECT 1 FROM macro_calibration WHERE asset='EURUSD'")
