"""BEA adapter (Core PCE m/m, Advance GDP q/q): the reference period, the exact line, "not yet", revisions —
and the key, which BEA echoes in every answer, never stored."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from ace_core.event_study import Figure
from ace_core.official import bea_reference, fetch_bea, fetch_official, parse_bea

PCE_AT = datetime(2026, 9, 25, 12, 30, tzinfo=UTC)  # 08:30 New York, about August
GDP_AT = datetime(2026, 10, 29, 12, 30, tzinfo=UTC)  # advance estimate of Q3
KEY = "SECRET-BEA-KEY-123"


def bea(rows: list[tuple[str, str, str, str]], *, error: str | None = None) -> bytes:
    body: dict[str, object] = {
        "Request": {"RequestParam": [{"ParameterName": "USERID", "ParameterValue": KEY}]}
    }
    if error:
        body["Error"] = {"APIErrorCode": "3", "APIErrorDescription": error}
    else:
        body["Results"] = {
            "Data": [
                {"LineNumber": ln, "LineDescription": desc, "TimePeriod": period, "DataValue": value}
                for ln, desc, period, value in rows
            ]
        }
    return json.dumps({"BEAAPI": body}).encode()


PCE_ROWS = [
    ("25", "PCE excluding food and energy", "2026M06", "0.1"),
    ("25", "PCE excluding food and energy", "2026M07", "0.1"),
    ("25", "PCE excluding food and energy", "2026M08", "0.2"),
    ("1", "Personal consumption expenditures (PCE)", "2026M08", "0.3"),  # another line: never taken
]


class Fake:
    def __init__(self, answer: bytes) -> None:
        self.answer = answer
        self.urls: list[str] = []

    def __call__(self, url: str, **_kwargs: object) -> bytes:
        self.urls.append(url)
        return self.answer


def test_reference_periods() -> None:
    assert bea_reference("bea_pce", PCE_AT) == "2026M08"
    assert bea_reference("bea_pce", datetime(2026, 1, 30, 13, 30, tzinfo=UTC)) == "2025M12"
    assert bea_reference("bea_gdp", GDP_AT) == "2026Q3"
    assert bea_reference("bea_gdp", datetime(2026, 1, 29, 13, 30, tzinfo=UTC)) == "2025Q4"


def test_core_pce_value_with_revisions_and_no_key_anywhere_stored() -> None:
    fake = Fake(bea(PCE_ROWS))
    result = fetch_bea("bea_pce", PCE_AT, key=KEY, fetch=fake)
    assert (result.status, result.values, result.period) == (
        "ok",
        {"us_core_pce_mm": Figure(0.2, "%")},
        "2026-08",
    )
    assert result.revisions == {
        "2026-07": {"us_core_pce_mm": Figure(0.1, "%")},
        "2026-06": {"us_core_pce_mm": Figure(0.1, "%")},
    }
    assert KEY in fake.urls[0]  # the request needs it …
    assert KEY not in result.raw and KEY not in result.url and KEY not in result.detail  # … nothing keeps it


def test_only_the_exact_line_counts_and_last_month_is_not_this_release() -> None:
    renamed = [("25", "Something else", "2026M08", "0.9")]
    assert fetch_bea("bea_pce", PCE_AT, key=KEY, fetch=Fake(bea(renamed))).status == "not_yet"
    old = [("25", "PCE excluding food and energy", "2026M07", "0.1")]
    result = fetch_bea("bea_pce", PCE_AT, key=KEY, fetch=Fake(bea(old)))
    assert result.status == "not_yet" and result.values == {}


def test_advance_gdp() -> None:
    rows = [
        ("1", "Gross domestic product", "2026Q2", "2.2"),
        ("1", "Gross domestic product", "2026Q3", "1.84"),
    ]
    result = fetch_bea("bea_gdp", GDP_AT, key=KEY, fetch=Fake(bea(rows)))
    assert (result.values, result.period) == ({"us_gdp_qq": Figure(1.8, "%")}, "2026-Q3")


def test_errors_never_carry_the_key() -> None:
    result = fetch_bea("bea_pce", PCE_AT, key=KEY, fetch=Fake(bea([], error="Invalid API UserId")))
    assert result.status == "error" and "Invalid API UserId" in result.detail and KEY not in result.detail
    assert parse_bea(bea(PCE_ROWS), "25", "PCE excluding food and energy")


def test_without_a_key_nothing_is_asked() -> None:
    fake = Fake(b"")
    result = fetch_official("bea_pce", PCE_AT, bea_key=None, fetch=fake)
    assert result.status == "error" and "BEA-Key" in result.detail and fake.urls == []


def test_a_key_in_bea_error_text_is_never_kept() -> None:
    from urllib.parse import quote

    body = bea([], error=f"Invalid UserID {KEY} in https://apps.bea.gov/api/data/?UserID={quote(KEY)}")
    result = fetch_bea("bea_pce", PCE_AT, key=KEY, fetch=Fake(body))
    assert result.status == "error"
    assert KEY not in result.detail and quote(KEY) not in result.detail and "***" in result.detail


def test_a_late_pce_release_belongs_to_the_month_before_last() -> None:
    assert bea_reference("bea_pce", datetime(2022, 12, 1, 13, 30, tzinfo=UTC)) == "2022M10"
    assert bea_reference("bea_pce", datetime(2026, 1, 6, 13, 30, tzinfo=UTC)) == "2025M11"
