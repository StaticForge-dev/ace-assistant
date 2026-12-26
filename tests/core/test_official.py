"""Official T+0 sources and prices (PLAN §14): nothing goes online — every request goes to a fake. The rules
pinned here: only the reference month counts, BLS rounding, the Fed sentence, fixed hosts, "not yet" instead
of last month's number, and "nicht verfügbar" instead of a guess."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from ace_core.event_study import Figure
from ace_core.official import (
    BLS_V1,
    BLS_V2,
    FED_FEED,
    SourceError,
    bls_values,
    download,
    family_of,
    fed_number,
    fed_upper_bound,
    fetch_bls,
    fetch_fed,
    fetch_official,
    parse_bls,
    reference_month,
    release_type,
    statement_link,
)
from ace_core.prices import binance_closes, parse_klines

CPI_AT = datetime(2026, 9, 11, 12, 30, tzinfo=UTC)  # 08:30 New York, about August
FOMC_AT = datetime(2026, 9, 16, 18, 0, tzinfo=UTC)


def bls_body(series: dict[str, dict[str, str]], status: str = "REQUEST_SUCCEEDED") -> bytes:
    return json.dumps(
        {
            "status": status,
            "message": [],
            "Results": {
                "series": [
                    {
                        "seriesID": sid,
                        "data": [
                            {"year": key[:4], "period": key[4:], "value": value}
                            for key, value in points.items()
                        ],
                    }
                    for sid, points in series.items()
                ]
            },
        }
    ).encode()


CPI_SERIES = {
    "CUSR0000SA0": {"2026M08": "334.131", "2026M07": "332.813"},
    "CUSR0000SA0L1E": {"2026M08": "330.500", "2026M07": "329.520"},
    "CUUR0000SA0": {"2026M08": "334.000", "2025M08": "323.000", "2026M13": "1.0"},
}


class Fake:
    def __init__(self, *answers: bytes | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, bytes | None]] = []

    def __call__(self, url: str, *, data: bytes | None = None, timeout_s: float = 10.0) -> bytes:
        self.calls.append((url, data))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


# --- release types --------------------------------------------------------------------------------


def test_known_titles_map_to_types_and_families() -> None:
    cpi = release_type("USD", "CPI m/m")
    assert cpi is not None and (cpi.key, cpi.family, cpi.source) == ("us_cpi_mm", "bls_cpi", "BLS")
    assert family_of("USD", "Core CPI m/m") == family_of("USD", "CPI y/y") == "bls_cpi"
    assert release_type("EUR", "CPI m/m") is None  # the title alone is not enough
    assert family_of("USD", "Retail Sales m/m") == "USD|Retail Sales m/m"
    claims = release_type("USD", "Unemployment Claims")
    assert claims is not None and claims.source is None  # known on purpose: "nicht verfügbar"
    later_gdp = release_type("USD", "Prelim GDP q/q")
    assert later_gdp is not None and later_gdp.source is None  # no vintage in the API: never guessed


def test_reference_month_is_the_month_before_in_new_york() -> None:
    assert reference_month(CPI_AT) == (2026, 8)
    assert reference_month(datetime(2026, 1, 9, 13, 30, tzinfo=UTC)) == (2025, 12)
    # 1 March 03:00 UTC is still 28 February in New York
    assert reference_month(datetime(2026, 3, 1, 3, 0, tzinfo=UTC)) == (2026, 1)


# --- BLS ------------------------------------------------------------------------------------------


def test_cpi_values_are_computed_like_bls_publishes_them() -> None:
    values = bls_values("bls_cpi", parse_bls(bls_body(CPI_SERIES)), (2026, 8))
    assert values == {
        "us_cpi_mm": Figure(0.4, "%"),  # 334.131 / 332.813 − 1 = 0.396 %
        "us_core_cpi_mm": Figure(0.3, "%"),  # 0.2974 %
        "us_cpi_yy": Figure(3.4, "%"),  # 3.4056 %
    }


def test_half_up_rounding_with_exact_decimals() -> None:
    points = {"CUSR0000SA0": {(2026, 8): Decimal("100.250"), (2026, 7): Decimal("100.000")}}
    assert bls_values("bls_cpi", points, (2026, 8))["us_cpi_mm"] == Figure(0.3, "%")  # 0.25 → 0.3, not 0.2
    points = {"CUSR0000SA0": {(2026, 8): Decimal("99.750"), (2026, 7): Decimal("100.000")}}
    assert bls_values("bls_cpi", points, (2026, 8))["us_cpi_mm"] == Figure(-0.3, "%")


def test_jobs_values() -> None:
    body = bls_body(
        {
            "CES0000000001": {"2026M08": "159950", "2026M07": "159788"},
            "LNS14000000": {"2026M08": "4.1", "2026M07": "4.2"},
        }
    )
    assert bls_values("bls_jobs", parse_bls(body), (2026, 8)) == {
        "us_nfp": Figure(162.0, "K"),
        "us_unemployment": Figure(4.1, "%"),
    }


def test_last_months_numbers_are_not_this_release() -> None:
    old = {"CUSR0000SA0": {"2026M07": "332.813", "2026M06": "332.568"}}
    result = fetch_bls("bls_cpi", CPI_AT, fetch=Fake(bls_body(old)))
    assert result.status == "not_yet"
    assert result.values == {}
    assert result.period == "2026-08"


def test_bls_without_key_uses_v1_and_with_key_v2() -> None:
    fake = Fake(bls_body(CPI_SERIES), bls_body(CPI_SERIES))
    assert fetch_bls("bls_cpi", CPI_AT, fetch=fake).status == "ok"
    assert fetch_bls("bls_cpi", CPI_AT, key="k123", fetch=fake).status == "ok"
    (url1, data1), (url2, data2) = fake.calls
    assert url1 == BLS_V1 and "registrationkey" not in json.loads(data1 or b"{}")
    assert url2 == BLS_V2 and json.loads(data2 or b"{}")["registrationkey"] == "k123"
    assert json.loads(data1 or b"{}")["startyear"] == "2025"  # a year back, for CPI y/y


@pytest.mark.parametrize(
    "answer",
    [
        SourceError("nicht erreichbar"),
        b"<html>",
        b"[]",
        bls_body({}, status="REQUEST_NOT_PROCESSED"),
    ],
)
def test_bls_failures_are_errors_never_values(answer: bytes | Exception) -> None:
    result = fetch_bls("bls_cpi", CPI_AT, fetch=Fake(answer))
    assert result.status == "error"
    assert result.values == {}
    assert result.detail


def test_bls_drops_points_it_cannot_read() -> None:
    body = bls_body({"CUSR0000SA0": {"2026M08": "-", "2026M07": "332.813", "2026S01": "1", "2026M13": "9"}})
    assert parse_bls(body) == {"CUSR0000SA0": {(2026, 7): Decimal("332.813")}}


# --- Federal Reserve ------------------------------------------------------------------------------


def fed_feed(*items: tuple[str, str]) -> bytes:
    body = "".join(
        f"<item><title>{title}</title><link><![CDATA[{link}]]></link>"
        "<pubDate>Wed, 16 Sep 2026 18:00:00 GMT</pubDate></item>"
        for title, link in items
    )
    return f'﻿<?xml version="1.0" encoding="utf-8" ?><rss><channel>{body}</channel></rss>'.encode()


STATEMENT = "https://www.federalreserve.gov/newsevents/pressreleases/monetary20260916a.htm"


@pytest.mark.parametrize(
    ("sentence", "upper"),
    [
        ("decided to lower the target range for the federal funds rate by 1/4 percentage point to 3-3/4 to "
         "4 percent", 4.0),
        ("decided to maintain the target range for the federal funds rate at 4-1/4 to 4-1/2 percent", 4.5),
        ("raise the target range for the federal funds rate by 50 basis points to 5 to 5-1/2 percent", 5.5),
        ("the target range for the federal funds rate at 0 to 1/4 percent", 0.25),
    ],
)  # fmt: skip
def test_the_rate_sentence_gives_the_upper_bound(sentence: str, upper: float) -> None:
    html = f"<p>The Committee <b>{sentence}</b>. More text.</p>"
    assert fed_upper_bound(html) == Figure(upper, "%")


def test_fed_numbers() -> None:
    assert fed_number("3-3/4") == Decimal("3.75")
    assert fed_number("4") == Decimal("4")
    assert fed_number("1/4") == Decimal("0.25")


def test_no_sentence_no_value() -> None:
    assert fed_upper_bound("<p>The Committee will continue to monitor.</p>") is None
    assert fed_upper_bound("target range for the federal funds rate at 5 to 4 percent") is None  # upside down


def test_only_the_statement_of_that_day_on_the_fed_host_counts() -> None:
    feed = fed_feed(
        ("Federal Reserve issues FOMC statement", STATEMENT.replace("0916", "0729")),
        ("Federal Reserve issues FOMC statement", "https://evil.example/monetary20260916a.htm"),
        ("Minutes of the FOMC", STATEMENT.replace("a.htm", "b.htm")),
    )
    assert statement_link(feed, FOMC_AT) is None
    assert (
        statement_link(fed_feed(("Federal Reserve issues FOMC statement", STATEMENT)), FOMC_AT) == STATEMENT
    )


def test_fed_flow() -> None:
    html = b"<p>maintain the target range for the federal funds rate at 3-3/4 to 4 percent</p>"
    fake = Fake(fed_feed(("Federal Reserve issues FOMC statement", STATEMENT)), html)
    result = fetch_fed(FOMC_AT, fetch=fake)
    assert (result.status, result.values, result.period) == (
        "ok",
        {"us_fed_rate": Figure(4.0, "%")},
        "2026-09-16",
    )
    assert [url for url, _ in fake.calls] == [FED_FEED, STATEMENT]
    assert fetch_fed(FOMC_AT, fetch=Fake(fed_feed())).status == "not_yet"
    assert fetch_fed(FOMC_AT, fetch=Fake(b"<!DOCTYPE x [<!ENTITY a 'b'>]><rss/>")).status == "error"
    unreadable = Fake(fed_feed(("Federal Reserve issues FOMC statement", STATEMENT)), b"<p>nothing</p>")
    assert fetch_fed(FOMC_AT, fetch=unreadable).status == "error"


def test_families_without_an_adapter_are_not_available() -> None:
    result = fetch_official("dol_claims", CPI_AT, fetch=Fake())
    assert result.status == "error"
    assert "keine offizielle Quelle" in result.detail


def test_download_refuses_plain_http() -> None:
    with pytest.raises(SourceError):
        download("http://api.bls.gov/publicAPI/v1/timeseries/data/")


# --- prices ---------------------------------------------------------------------------------------

T = datetime(2026, 9, 11, 12, 28, tzinfo=UTC)


def kline(moment: datetime, close: str) -> list[object]:
    return [int(moment.timestamp() * 1000), "1", "2", "0.5", close, "10", 0, "0", 1, "0", "0", "0"]


def test_klines_are_checked() -> None:
    body = json.dumps(
        [
            kline(T, "100.5"),
            kline(T + timedelta(minutes=1), "nan"),
            kline(T + timedelta(seconds=90), "101"),  # not a whole minute
            kline(T + timedelta(minutes=2), "-1"),
            [1, 2],
            "x",
        ]
    ).encode()
    assert parse_klines(body) == {T: 100.5}
    with pytest.raises(ValueError):
        parse_klines(b'{"code": -1}')


def test_binance_window_and_symbols() -> None:
    body = json.dumps(
        [kline(T - timedelta(minutes=1), "99"), kline(T, "100"), kline(T + timedelta(minutes=5), "1")]
    )
    fake = Fake(body.encode())
    window = binance_closes("BTC", T, T + timedelta(minutes=5), fetch=fake)
    assert window is not None and window.closes == {T: 100.0}  # outside [start, end) is dropped
    assert window.raw == body and window.symbol == "BTCUSDT"  # the whole answer is kept
    url = fake.calls[0][0]
    assert url.startswith("https://data-api.binance.vision/api/v3/klines?symbol=BTCUSDT&interval=1m")
    assert "limit=5" in url
    eur = Fake(body.encode())
    window = binance_closes("EURUSDT", T, T + timedelta(minutes=5), fetch=eur)  # Binance's EUR/USDT stands in
    assert window is not None and window.symbol == "EURUSDT" and "symbol=EURUSDT&" in eur.calls[0][0]
    assert binance_closes("XAU", T, T + timedelta(minutes=5), fetch=Fake()) is None  # unknown asset
    assert binance_closes("BTC", T, T + timedelta(minutes=5), fetch=Fake(SourceError("down"))) is None
    assert binance_closes("BTC", T, T + timedelta(days=1), fetch=Fake()) is None  # too many candles
