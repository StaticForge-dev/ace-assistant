"""Makro-Radar in the HUD (PLAN §14): Ace's own hit rate per release type and the T+0 chart of BTC/ETH."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from ace_core.event_study import Figure
from ace_core.macro_views import MIN_SCORED, reaction_window, record_window
from ace_core.prices import PriceWindow
from ace_protocol.models import Window

AT = datetime(2026, 9, 11, 12, 30, tzinfo=UTC)


class Radar:
    def __init__(self, per_type: dict[str, dict[str, int]]) -> None:
        self.per_type = per_type

    def calibration(self, type_key: str | None = None) -> dict[str, int]:
        empty = {
            "logged": 0,
            "closed": 0,
            "directional": 0,
            "hits": 0,
            "unclear": 0,
            "late": 0,
            "excluded": 0,
        }
        return self.per_type.get(type_key, empty) if type_key else empty


def stats(logged: int, directional: int, hits: int, unclear: int = 0) -> dict[str, int]:
    return {"logged": logged, "closed": logged, "directional": directional, "hits": hits, "unclear": unclear,
            "late": 1, "excluded": 0}  # fmt: skip


def test_the_hit_rate_needs_enough_scored_cases() -> None:
    window = record_window(Radar({"us_cpi_mm": stats(9, 7, 5, 2), "us_nfp": stats(3, 2, 2)}))
    Window.model_validate(window)
    rows = {r[0]: r for r in window["data"]["rows"]}
    cpi = next(r for name, r in rows.items() if "Vormonat" in name)
    assert cpi[1:5] == [9, 7, 5, "71 %"]
    small = [r for r in window["data"]["rows"] if r[2] == 2][0]
    assert small[4] == "zu wenig Fälle (2)"  # never a rate from 2 cases
    total = window["data"]["rows"][-1]
    assert total[0] == "Alle zusammen" and total[1:4] == [12, 9, 7] and total[4] == "78 %"
    assert MIN_SCORED == 5


def test_no_record_yet_is_said() -> None:
    window = record_window(Radar({}))
    Window.model_validate(window)
    assert window["data"]["rows"] == [] and "Noch keine" in window["data"]["empty_text"]


def release(**kw: Any) -> Any:
    base = {"event_id": "e1", "type_key": "us_cpi_mm", "at": AT, "state": "ok", "consensus": "0,3 %",
            "previous": "0,2 %", "actual": Figure(0.4, "%"), "source": "BLS"}  # fmt: skip
    return SimpleNamespace(**{**base, **kw})


def closes(start: datetime, minutes: int, price: float, step: float, skip: set[int] = frozenset()) -> dict:
    return {start + timedelta(minutes=i): price + step * i for i in range(minutes) if i not in skip}


def test_the_reaction_is_drawn_against_the_last_close_before_the_release() -> None:
    start = AT - timedelta(minutes=30)
    data = {"BTC": closes(start, 60, 60_000.0, 10.0, skip={45}), "ETH": None}

    def prices(asset: str, a: datetime, b: datetime) -> PriceWindow | None:
        got = data[asset]
        return None if got is None else PriceWindow(got, "[]", "https://x", asset)

    now = AT + timedelta(minutes=30)
    window = reaction_window(release(), now, prices)
    Window.model_validate(window)
    assert window["type"] == "chart" and window["data"]["categories"][0] == -30
    assert window["data"]["categories"][-1] == 29  # never a minute that has not happened
    btc = window["data"]["series"][0]
    reference = 60_000.0 + 10.0 * 29  # the last close BEFORE 12:30
    zero = window["data"]["categories"].index(0)
    assert btc["values"][zero] == round(100 * ((60_000.0 + 300.0) / reference - 1), 3)
    assert btc["values"][window["data"]["categories"].index(15)] is None  # a gap stays a gap
    assert "ohne ETH" in window["title"] and "0.4" in window["title"]


def test_no_prices_means_an_honest_note_not_a_chart() -> None:
    window = reaction_window(release(), AT + timedelta(minutes=5), lambda *a: None)
    Window.model_validate(window)
    assert window["type"] == "stats" and window["data"]["figures"][0]["value"] is None


def test_the_chart_opens_once_then_follows_quietly() -> None:
    from ace_desktop.services import ReactionClock

    class Hub:
        connected = True

        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def broadcast(self, message: dict[str, Any]) -> bool:
            self.sent.append(message)
            return True

    class Kill:
        on = False

        def is_set(self) -> bool:
            return self.on

    now = [AT + timedelta(minutes=2)]
    empty = {"logged": 0, "closed": 0, "directional": 0, "hits": 0, "unclear": 0, "late": 0, "excluded": 0}
    radar = SimpleNamespace(latest_official=lambda _now: release(), calibration=lambda _t=None: empty)
    hub, kill = Hub(), Kill()
    start = AT - timedelta(minutes=30)
    prices = lambda asset, a, b: PriceWindow(closes(start, 120, 100.0, 1.0), "[]", "u", asset)  # noqa: E731
    clock = ReactionClock(radar, hub, clock=lambda: now[0], killswitch=kill, prices=prices, update_s=300)
    assert asyncio.run(clock.tick()) == "opened"
    assert asyncio.run(clock.tick()) is None  # not again within 5 minutes
    now[0] += timedelta(minutes=6)
    assert asyncio.run(clock.tick()) == "updated"
    assert [m["kind"] for m in hub.sent] == ["window", "window.update"]
    kill.on = True
    now[0] += timedelta(minutes=6)
    assert asyncio.run(clock.tick()) is None  # „Ace stopp“: nothing opens
    kill.on = False
    now[0] = AT + timedelta(minutes=60)  # T+60: one last refresh, whatever the throttle says (Codex)
    assert asyncio.run(clock.tick()) == "final"
    # PLAN §14: at T+60, together with it, Ace shows his own hit rate — once
    assert hub.sent[-1]["payload"]["id"] == "app-macrorecord" and hub.sent[-1]["kind"] == "window"
    assert asyncio.run(clock.tick()) is None
    now[0] = AT + timedelta(minutes=95)
    assert asyncio.run(clock.tick()) is None  # later it is history


def test_a_failed_fetch_at_t60_never_freezes_an_incomplete_chart() -> None:
    from ace_desktop.services import ReactionClock

    class Hub:
        connected = True

        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def broadcast(self, message: dict[str, Any]) -> bool:
            self.sent.append(message)
            return True

    class Kill:
        def is_set(self) -> bool:
            return False

    empty = {"logged": 0, "closed": 0, "directional": 0, "hits": 0, "unclear": 0, "late": 0, "excluded": 0}
    radar = SimpleNamespace(latest_official=lambda _now: release(), calibration=lambda _t=None: empty)
    up = [False]
    start = AT - timedelta(minutes=30)

    def prices(asset: str, a: datetime, b: datetime) -> PriceWindow | None:
        return PriceWindow(closes(start, 120, 100.0, 1.0), "[]", "u", asset) if up[0] else None

    now = [AT + timedelta(minutes=60)]
    hub = Hub()
    clock = ReactionClock(radar, hub, clock=lambda: now[0], killswitch=Kill(), prices=prices, update_s=300)
    assert asyncio.run(clock.tick()) == "opened"  # source down: the honest note, not final
    assert sum(1 for m in hub.sent if m["payload"]["id"] == "app-macrorecord") == 1
    up[0] = True
    now[0] += timedelta(minutes=6)
    assert asyncio.run(clock.tick()) == "final"  # retried and completed
    assert sum(1 for m in hub.sent if m["payload"]["id"] == "app-macrorecord") == 1  # the table only once


def test_a_failed_table_is_retried_even_after_the_chart_is_final() -> None:
    """Codex round 3: chart and table are tracked apart — a table that failed once comes on the next tick."""
    from ace_desktop.services import ReactionClock

    class Hub:
        connected = True

        def __init__(self) -> None:
            self.sent: list[dict[str, Any]] = []

        async def broadcast(self, message: dict[str, Any]) -> bool:
            self.sent.append(message)
            return True

    class Kill:
        def is_set(self) -> bool:
            return False

    empty = {"logged": 0, "closed": 0, "directional": 0, "hits": 0, "unclear": 0, "late": 0, "excluded": 0}
    broken = [True]

    def calibration(_t: str | None = None) -> dict[str, int]:
        if broken[0]:
            raise OSError("db busy")
        return empty

    radar = SimpleNamespace(latest_official=lambda _now: release(), calibration=calibration)
    start = AT - timedelta(minutes=30)
    prices = lambda asset, a, b: PriceWindow(closes(start, 120, 100.0, 1.0), "[]", "u", asset)  # noqa: E731
    now = [AT + timedelta(minutes=61)]
    hub = Hub()
    clock = ReactionClock(radar, hub, clock=lambda: now[0], killswitch=Kill(), prices=prices)
    with pytest.raises(OSError):
        asyncio.run(clock.tick())  # chart final, table failed
    broken[0] = False
    now[0] += timedelta(minutes=1)
    assert asyncio.run(clock.tick()) == "record"
    assert hub.sent[-1]["payload"]["id"] == "app-macrorecord"
    assert asyncio.run(clock.tick()) is None


def test_a_question_about_cpi_never_gets_another_publication(tmp_path: Any) -> None:
    from ace_desktop.reflex.macro import parse

    call = parse("Wie hat Bitcoin auf die CPI-Daten reagiert?")
    assert call.args == {"kind": "cpi"}
    assert parse("Zeig mir den Chart zum letzten Termin").args == {}


def test_sentences() -> None:
    from ace_desktop.reflex.fastpath import match
    from ace_desktop.reflex.macro import parse

    for sentence in ("Wie gut sind deine Makro-Prognosen?", "Zeig mir deine Trefferquote"):
        assert parse(sentence).tool == "macro.record", sentence
        assert match(sentence, {})[0].tool == "macro.record"
    for sentence in ("Zeig mir den Chart zum letzten Termin", "Wie hat Bitcoin auf die CPI-Daten reagiert?"):
        assert parse(sentence).tool == "macro.reaction", sentence
        assert match(sentence, {})[0].tool == "macro.reaction"
    assert parse("Was steht heute an Wirtschaftsdaten an?").tool == "macro.calendar"


# --- weekly study (plan-audit 1.101: „wöchentlich neu berechnet“) ----------------------------------------
def test_the_weekly_study_compares_this_monday_with_the_last() -> None:
    from ace_core.macro_views import SHOW_WEEK, week_start, week_window

    asked: list[datetime] = []

    class WeekRadar:
        methodology = SimpleNamespace(min_test_n=5)

        def study(self, type_key: str, asset: str, horizon: int, *, before: datetime) -> Any:
            asked.append(before)
            if type_key != "us_cpi_mm" or asset != "BTC":
                return SimpleNamespace(n=0, n_test=0, test_hits=0, validated=False)
            later = before.day == 26  # this week has more history than the last
            return SimpleNamespace(
                n=20 if later else 14, n_test=6 if later else 4, test_hits=4 if later else 3, validated=later
            )

    now = datetime(2026, 10, 28, 22, 30, tzinfo=UTC)  # Wednesday night
    window = week_window(WeekRadar(), now)
    Window.model_validate(window)
    monday = week_start(now)
    assert (monday.isoformat(), monday.weekday()) == ("2026-10-26T00:00:00+01:00", 0)
    assert set(asked) == {monday, monday - timedelta(days=7)}
    [row] = window["data"]["rows"]
    assert row[1:] == [20, 6, "67 %", "zu wenig Fälle (4) · 14 Fälle / 4 Test", "ja"]
    assert "Montag 26.10." in window["title"]
    assert SHOW_WEEK in record_window(Radar({}))["actions"]


def test_the_week_starts_on_monday_midnight_in_berlin() -> None:
    from ace_core.macro_views import week_start

    sunday_late = datetime(2026, 11, 1, 22, 59, tzinfo=UTC)  # 23:59 Berlin, Sunday
    monday_early = datetime(2026, 11, 1, 23, 0, tzinfo=UTC)  # 00:00 Berlin, Monday
    assert week_start(sunday_late).day == 26 and week_start(monday_early).day == 2


def test_the_weekly_study_runs_on_the_real_radar(tmp_path: Any) -> None:
    from ace_core.event_study import load_methodology
    from ace_core.macro import MacroConfig
    from ace_core.macro_radar import MacroRadar
    from ace_core.macro_views import week_window
    from ace_kernel.db import Database

    radar = MacroRadar(Database(tmp_path / "m.db"), MacroConfig(), load_methodology("v1"), clock=lambda: AT)
    window = week_window(radar, AT)
    Window.model_validate(window)
    assert window["data"]["rows"] == [] and "Noch keine auswertbaren" in window["data"]["empty_text"]
