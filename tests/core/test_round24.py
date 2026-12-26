"""Codex round 24 (Makro-Radar, M6h): what Noah hears agrees with what the radar uses; garbage stays out."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from ace_core.macro import MacroConfig, parse_calendar
from ace_core.macro_radar import Scenario
from ace_core.macro_t0 import T0Service, alert_text, scenario_sentence
from ace_core.official import parse_bea

from .test_macro_radar import CPI_AT, CPI_OK, CPI_WEEK, Official, history, setup
from .test_macro_t0 import cpi_event


def test_the_numbers_said_with_a_direction_come_from_where_the_direction_came_from() -> None:  # 24.03
    scenario = Scenario(
        "e1", "BTC", 30, datetime(2026, 12, 1, tzinfo=UTC), True, 20, 0.1,
        directions={"above": "down", "inline": None, "below": None},
        buckets={"above": (5, 0.002, 0.6)},  # the whole sample leans up …
        n_test=5, test_hits=4, excluded={}, bucket_z=0.5, methodology={},
        train={"above": (3, -0.001, 2 / 3)},  # … the training part, which decided „runter“, leans down
    )  # fmt: skip
    text = scenario_sentence(scenario, "CPI")
    assert "meist runter (2 von 3, Median -0,1 %)" in text


def unconfirm(db: Any) -> None:
    with db.transaction() as conn:
        conn.execute("UPDATE macro_scenarios SET confirmed_at=NULL")


def test_an_interrupted_freeze_is_confirmed_before_the_release() -> None:  # 24.11
    db, radar, clock = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=30))
    radar.register()
    event_id = cpi_event().id
    unconfirm(db)  # a crash right after step 1
    assert radar.scenario(event_id, "BTC", 30) is None
    clock.now = CPI_AT - timedelta(minutes=20)
    radar.register()
    assert radar.scenario(event_id, "BTC", 30) is not None
    unconfirm(db)
    clock.now = CPI_AT + timedelta(seconds=1)  # after the release: never confirmed any more
    radar.register()
    assert radar.scenario(event_id, "BTC", 30) is None


def test_the_warning_says_the_frozen_consensus_not_a_later_feed_value() -> None:  # 24.05
    db, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=50))
    history(db, 20)
    radar.register()  # frozen with 0.3 %
    late = replace(cpi_event(), forecast="0.9%")  # the feed changed while the warning waited (Not-Aus)
    text = alert_text(radar)((late,), MacroConfig(), now=CPI_AT - timedelta(minutes=40))
    assert "Prognose 0,3 %" in text and "0,9" not in text


def test_t0_keeps_the_configured_impacts() -> None:  # 24.13
    db, radar, clock = setup(CPI_WEEK, now=CPI_AT - timedelta(minutes=30), official=Official(CPI_OK))
    radar.tick()
    clock.now = CPI_AT + timedelta(seconds=30)
    radar.tick()
    radar._config = MacroConfig(impacts=("Medium",))
    assert T0Service(radar, db, clock=clock).due_claims() == []
    radar._config = MacroConfig()
    assert len(T0Service(radar, db, clock=clock).due_claims()) == 1


BEA_VALUES = [("0.3", True), ("1,234.5", True), ("-12,345", True),
              ("0,3", False), ("1,,2", False), ("12,34", False), ("1,2345", False)]  # fmt: skip


@pytest.mark.parametrize(("value", "ok"), BEA_VALUES)
def test_bea_numbers_need_real_thousands_groups(value: str, ok: bool) -> None:  # 24.08
    body = {"BEAAPI": {"Results": {"Data": [
        {"LineNumber": "1", "LineDescription": "x", "TimePeriod": "2026M10", "DataValue": value}
    ]}}}  # fmt: skip
    assert bool(parse_bea(json.dumps(body).encode(), "1", "x")) is ok


def test_a_feed_with_only_garbage_is_no_empty_week() -> None:  # 24.14
    with pytest.raises(ValueError, match="keine gültigen Termine"):
        parse_calendar(b'[{"error": "temporarily unavailable"}]')
    assert parse_calendar(b"[]") == ()
