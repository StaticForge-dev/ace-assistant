"""PLAN §14: the Makro-Radar's results as „Event-Check“ in the Markt-Puls — from Ace's own data only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from ace_core.event_check import event_check
from ace_core.event_study import load_methodology

NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)


def _release(
    event_id: str, type_key: str, at: datetime, state: str, actual: Any = None, consensus: str = ""
) -> Any:
    return SimpleNamespace(
        event_id=event_id, type_key=type_key, at=at, state=state, actual=actual, source="BLS",
        consensus=consensus, previous="0,4 %",
    )  # fmt: skip


class Radar:
    def __init__(self, releases: list[Any], scored: int = 0, hits: int = 0) -> None:
        self.releases, self.scored, self.hits = releases, scored, hits

    def releases_between(self, start: datetime, end: datetime) -> list[Any]:
        return [r for r in self.releases if start <= r.at < end]

    def prediction(self, event_id: str, asset: str, horizon: int) -> dict[str, Any] | None:
        return {"bucket": "above"} if event_id == "cpi" else None

    def frozen_figures(self, event_id: str) -> tuple[str, str]:
        return ("0,3 %", "0,4 %") if event_id == "cpi" else ("", "")

    def reaction(self, at: datetime, asset: str, horizon: int) -> float | None:
        return -0.0081 if asset == "BTC" and horizon == 30 else None

    def calibration(self) -> dict[str, int]:
        return {"directional": self.scored, "hits": self.hits}

    methodology = load_methodology()
    studies: dict[tuple[str, str], Any] = {}  # noqa: RUF012 — per test: (type, asset) → study at a moment

    def study(self, type_key: str, asset: str, horizon: int, *, before: datetime) -> Any:
        found = self.studies.get((type_key, asset))
        return found(before) if found else SimpleNamespace(n=0, n_test=0, validated=False)


def test_a_past_release_shows_consensus_actual_surprise_and_btc_move() -> None:
    cpi = _release("cpi", "us_cpi_mm", NOW - timedelta(days=1), "ok", SimpleNamespace(value=0.4, unit="%"))
    text = event_check(Radar([cpi]), NOW, UTC)
    row = next(line for line in text.splitlines() if line.startswith("| ") and "14.10." in line)
    assert "0,3 %" in row and "0,4 % (BLS)" in row and "über Konsens" in row and "-0,81 %" in row


def test_missing_data_is_said_never_estimated() -> None:
    late = _release("claims", "us_claims", NOW - timedelta(hours=2), "unavailable")
    text = event_check(Radar([late]), NOW, UTC)
    assert "| — | nicht verfügbar | — |" in text  # no consensus, no value, no bucket


def test_upcoming_dates_and_the_hit_rate() -> None:
    nfp = _release("nfp", "us_nfp", NOW + timedelta(days=1), "pending", consensus="120K")
    text = event_check(Radar([nfp], scored=7, hits=5), NOW, UTC)
    assert "Kommende wichtige Termine" in text and "120K" in text
    assert "5 von 7 Prognosen mit Richtung lagen richtig" in text


def test_an_empty_radar_says_so_honestly() -> None:
    text = event_check(Radar([]), NOW, UTC)
    assert "noch keine offiziellen Werte" in text and "keine im Radar" in text and "noch zu wenig" in text


def test_a_pipe_from_a_source_never_breaks_the_table() -> None:
    odd = _release("x", "us_x", NOW - timedelta(hours=1), "pending", consensus="1|2")
    odd.state = "ok"
    odd.actual = SimpleNamespace(value=1.0, unit="%")
    text = event_check(Radar([odd]), NOW, UTC)
    row = next(line for line in text.splitlines() if "1/2" in line)
    assert row.count("|") == 7


# --- T−60 sentiment (PLAN §14): Crypto Fear & Greed next to the positioning ---------------------------------


def test_the_t60_positioning_says_the_fear_and_greed_mood() -> None:
    from ace_core.macro_t0 import positioning_sentence

    said = positioning_sentence({"funding": "0.0001", "oi_usd": "4800000000", "fng": "72"})
    assert "Funding +0,010 %" in said and "Stimmung laut Fear-&-Greed-Index: 72 von 100, Gier." in said
    fear = "Stimmung laut Fear-&-Greed-Index: 10 von 100, extreme Angst."
    assert positioning_sentence({"fng": "10"}) == fear


def test_a_garbage_mood_is_never_spoken() -> None:
    from ace_core.macro_t0 import positioning_sentence

    for bad in ("101", "-5", "５０", "50.5", "", "x"):
        assert "Stimmung" not in positioning_sentence({"fng": bad})


def test_the_index_is_read_only_as_a_whole_number() -> None:
    import json

    from ace_core.trading import FEAR_GREED, Market

    def fetch(value: object) -> object:
        def get(url: str, timeout_s: float) -> bytes:
            assert url == FEAR_GREED
            return json.dumps({"data": [{"value": value}]}).encode()

        return get

    assert Market(fetch=fetch("53")).sentiment() == {"fng": "53"}
    for bad in ("101", "abc", 53, None):
        assert Market(fetch=fetch(bad)).sentiment() == {}


# --- T−60 liquidations (PLAN §14): OKX public BTC liquidations of the last hour --------------------------


def _okx(details: object) -> object:
    import json

    def get(url: str, timeout_s: float) -> bytes:
        return json.dumps({"code": "0", "data": [{"details": details}]}).encode()

    return get


def _liq(side: str, sz: str, px: str, minutes_ago: int, now: datetime) -> dict[str, str]:
    ts = str(int((now - timedelta(minutes=minutes_ago)).timestamp() * 1000))
    return {"posSide": side, "sz": sz, "bkPx": px, "ts": ts}


def test_liquidations_of_the_last_hour_in_dollars() -> None:
    from ace_core.trading import Market

    details = [_liq("long", "100", "80000", 5, NOW), _liq("short", "10", "80000", 30, NOW),
               _liq("long", "999", "80000", 90, NOW)]  # fmt: skip
    out = Market(fetch=_okx(details), clock=lambda: NOW).liquidations()
    assert out == {"liq_long_usd": "80000", "liq_short_usd": "8000"}  # 100 × 0,01 BTC × 80 000 $


def test_a_full_page_inside_the_hour_is_a_lower_bound() -> None:
    from ace_core.macro_t0 import positioning_sentence
    from ace_core.trading import Market

    details = [_liq("long", "1000", "80000", 1, NOW), _liq("short", "2", "80000", 2, NOW)]
    out = Market(fetch=_okx(details), clock=lambda: NOW).liquidations()
    assert out["liq_partial"] == "1"
    said = positioning_sentence(out)
    assert "mindestens Longs 800 Tausend, Shorts 1 Tausend Dollar" in said  # 1 600 $ → down


def test_a_malformed_entry_gives_no_number_at_all() -> None:
    from ace_core.trading import Market

    for bad in ([{"posSide": "long", "sz": "1e3", "bkPx": "80000", "ts": "1"}], [{"posSide": "x"}], "nope"):
        assert Market(fetch=_okx(bad), clock=lambda: NOW).liquidations() == {}
    empty = Market(fetch=_okx([]), clock=lambda: NOW).liquidations()
    # an empty page proves nothing about the hour: a lower bound
    assert empty == {"liq_long_usd": "0", "liq_short_usd": "0", "liq_partial": "1"}


def test_a_future_or_absurd_timestamp_never_counts_or_breaks() -> None:
    """Codex 2026-10-15: a liquidation dated tomorrow is not „the last hour“; a huge one must not raise."""
    from ace_core.trading import Market

    future = [_liq("long", "100", "80000", -60 * 24, NOW), _liq("short", "1", "80000", 5, NOW)]
    out = Market(fetch=_okx(future), clock=lambda: NOW).liquidations()
    assert out["liq_long_usd"] == "0" and out["liq_short_usd"] == "800"
    absurd = [{"posSide": "long", "sz": "1", "bkPx": "80000", "ts": "99999999999999999999"}]
    assert Market(fetch=_okx(absurd), clock=lambda: NOW).liquidations() == {}


def test_an_absurdly_large_liquidation_is_no_number() -> None:
    """Codex round 2: a total beyond Decimal's precision must not raise past the warning."""
    from ace_core.trading import Market

    huge = [_liq("long", "1" + "0" * 19, "9" * 20, 1, NOW)]
    assert Market(fetch=_okx(huge), clock=lambda: NOW).liquidations() == {}


def test_a_future_entry_never_removes_the_lower_bound() -> None:
    """Codex round 3: one future-dated entry on a full page must not make the sums look complete."""
    from ace_core.trading import Market

    page = [_liq("long", "10", "80000", -5, NOW), _liq("long", "10", "80000", 3, NOW)]
    assert Market(fetch=_okx(page), clock=lambda: NOW).liquidations()["liq_partial"] == "1"
    page.append(_liq("short", "1", "80000", 90, NOW))  # reaches back past the hour: complete
    assert "liq_partial" not in Market(fetch=_okx(page), clock=lambda: NOW).liquidations()


def test_the_weekly_study_stands_as_of_monday_and_only_changes_with_the_week() -> None:
    """PLAN §14 „wöchentlich neu berechnet“ (1.101d): the Markt-Puls carries the study as of Monday 00:00."""
    radar = Radar([])
    assert "Stand Montag 12.10." in event_check(
        radar, NOW
    ) and "noch keine ausgewerteten Fälle" in event_check(radar, NOW)

    def cpi(before: datetime) -> Any:  # 14 cases before this Monday, more the week after
        n = 14 if before < datetime(2026, 10, 19, tzinfo=UTC) else 15
        return SimpleNamespace(n=n, n_test=5, validated=True, test_hits=4, test_rate=0.8)

    radar.studies = {("us_cpi_mm", "EURUSDT"): cpi}
    text = event_check(radar, NOW)
    assert "EUR/USDT (≈ EUR/USD) | 14 |" in text and "| ja |" in text
    assert event_check(radar, NOW + timedelta(days=3)) == text  # Thursday: the same Monday's study
