"""What Ace says from the Makro-Radar: the T−60 warning with the frozen scenario and the news rule, and the
T+0 announcement — once per publication, never started late, delivered through the same MacroClock as the
warning. The radar round (network) runs on its own clock; claiming never waits for it."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

from ace_core.event_study import Figure
from ace_core.macro import Health, MacroConfig, MacroEvent, event_id, spoken_calendar
from ace_core.macro_t0 import (
    ANNOUNCE_WINDOW,
    WAIT_FOR_PARTS,
    T0Service,
    alert_text,
    news_rule_sentence,
    spoken_t0,
    t0_history,
)
from ace_core.official import Result
from ace_desktop import services
from ace_kernel.killswitch import KillSwitch

from .test_macro_radar import CPI_AT, CPI_OK, CPI_WEEK, Official, history, raw, setup


def cpi_event(title: str = "CPI m/m", at=CPI_AT) -> MacroEvent:  # noqa: ANN001
    return MacroEvent(event_id("USD", title, at), title, "USD", at, "High", "0.3%", "0.2%")


# --- T-60 words ---------------------------------------------------------------------------------------


def test_the_warning_names_the_indicator_and_says_it_is_aces_study() -> None:
    db, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=60))
    history(db, 20)
    text = alert_text(radar)((cpi_event(),), MacroConfig(), now=CPI_AT - timedelta(minutes=60))
    assert text.startswith("In 60 Minuten, um 14:30, laut Forex Factory: US CPI m/m")
    assert "Laut Aces Studie zu Verbraucherpreise zum Vormonat (BTC nach 30 Minuten):" in text
    assert "über Erwartung meist runter (7 von 7" in text and "unter Erwartung meist hoch" in text
    assert "geprüft an 6 neueren Fällen, 6 Treffer" in text
    assert "Deine News-Regel: keine neuen Positionen von 14:15 bis 14:30 Uhr." in text
    assert radar.scenario(cpi_event().id, "BTC", 30) is not None


def test_without_enough_history_the_warning_says_unclear() -> None:
    _, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=60))
    text = alert_text(radar)((cpi_event(),), MacroConfig(), now=CPI_AT - timedelta(minutes=60))
    assert "Richtung laut Aces Studie zu Verbraucherpreise zum Vormonat unklar" in text
    assert "erst 0 brauchbare Fälle" in text and "meist" not in text


def test_an_unknown_release_gets_no_history_sentence_and_a_rule_can_be_off() -> None:
    _, radar, _ = setup([raw("Retail Sales m/m", CPI_AT)], now=CPI_AT - timedelta(minutes=60))
    event = cpi_event("Retail Sales m/m")
    text = alert_text(radar)((event,), MacroConfig(quiet=timedelta()), now=CPI_AT - timedelta(minutes=60))
    assert "Studie" not in text and "unklar" not in text and "News-Regel" not in text
    assert news_rule_sentence((), MacroConfig()) == ""


def test_the_news_rule_window_includes_releases_close_by() -> None:
    later = cpi_event("Retail Sales m/m", CPI_AT + timedelta(minutes=10))
    sentence = news_rule_sentence((cpi_event(),), MacroConfig(), [later])
    assert sentence == "Deine News-Regel: keine neuen Positionen von 14:15 bis 14:40 Uhr."


def test_a_broken_history_never_breaks_the_warning() -> None:
    _, radar, _ = setup(CPI_WEEK[:1], now=CPI_AT - timedelta(minutes=60))

    def boom(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("kaputt")

    radar.scenario = boom  # type: ignore[method-assign]
    text = alert_text(radar)((cpi_event(),), MacroConfig(), now=CPI_AT - timedelta(minutes=60))
    assert text.startswith("In 60 Minuten") and "News-Regel" in text


# --- T+0 words ----------------------------------------------------------------------------------------


def announce_ready(official: Official):  # noqa: ANN201
    db, radar, clock = setup(CPI_WEEK, now=CPI_AT - timedelta(minutes=30), official=official)
    radar.tick()  # frozen at T-30 (consensus included)
    clock.now = CPI_AT + timedelta(seconds=30)
    radar.tick()  # the radar clock fetched the values
    return db, radar, clock, T0Service(radar, db, clock=clock)


def test_the_t0_words_compare_with_the_consensus() -> None:
    _, radar, clock, t0 = announce_ready(Official(CPI_OK))
    claims = t0.due_claims()
    assert len(claims) == 1
    text = t0.text()(t0.current(claims[0]), t0.config, now=clock.now)
    assert text.startswith("Laut BLS:")
    assert "Verbraucherpreise zum Vormonat 0,4 % statt erwartet 0,3 % — höher als erwartet" in text
    assert "Kerninflation zum Vormonat 0,3 %, wie erwartet" in text
    assert "Verbraucherpreise zum Vorjahr 3,4 % statt erwartet 3,3 %" in text
    assert "Richtung laut Aces Studie unklar." in text  # no history: no direction


def test_nfp_is_said_in_thousands() -> None:
    nfp = Result("ok", {"us_nfp": Figure(162.0, "K")}, "2026-08", "BLS")
    rows = [raw("Non-Farm Employment Change", CPI_AT, forecast="98K")]
    _, radar, clock = setup(rows, now=CPI_AT - timedelta(minutes=5), official=Official(nfp))
    radar.tick()
    clock.now = CPI_AT
    radar.tick()
    text = spoken_t0(tuple(radar.releases_at(CPI_AT)), MacroConfig(), now=CPI_AT, radar=radar)
    assert "neue Stellen 162 Tausend statt erwartet 98 Tausend — höher als erwartet" in text


def test_disagreeing_studies_are_unclear() -> None:
    class Fake:
        def __init__(self, words: dict[str, str]) -> None:
            self.words = words

        def prediction(self, event: str, *_: object) -> dict[str, object]:
            return {"bucket": "above", "predicted": self.words[event], "late": 0, "excluded": None}

        def scenario(self, *_: object) -> None:
            return None

    releases = tuple(r for r in announce_ready(Official(CPI_OK))[1].releases_at(CPI_AT))
    words = {r.event_id: ("up" if i == 0 else "down") for i, r in enumerate(releases)}
    assert "widersprechen sich" in t0_history(Fake(words), releases)  # type: ignore[arg-type]
    same = {r.event_id: "down" for r in releases}
    text = t0_history(Fake(same), releases)  # type: ignore[arg-type]
    assert (
        text.startswith("Laut Aces Studie fiel BTC nach so einer Überraschung bei") and "ebenso bei" in text
    )


def test_the_official_value_is_said_even_when_the_history_part_fails() -> None:
    _, radar, clock, t0 = announce_ready(Official(CPI_OK))

    def boom(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("kaputt")

    radar.prediction = boom  # type: ignore[method-assign]
    claim = t0.due_claims()[0]
    text = t0.text()(t0.current(claim), t0.config, now=clock.now)
    assert text.startswith("Laut BLS:") and "Richtung" not in text


# --- T+0 claims ---------------------------------------------------------------------------------------


def test_claiming_never_goes_online() -> None:
    official = Official(CPI_OK)
    db, radar, clock = setup(CPI_WEEK, now=CPI_AT, official=official)
    t0 = T0Service(radar, db, clock=clock)
    assert t0.due_claims() == [] and official.calls == []  # values come only from the radar clock


def test_the_parts_of_a_publication_are_awaited_briefly() -> None:
    partial = Result("ok", {"us_cpi_mm": Figure(0.4, "%")}, "2026-08", "BLS")
    _, radar, clock, t0 = announce_ready(Official(partial))
    assert t0.due_claims() == []  # two parts still pending: wait
    clock.now += WAIT_FOR_PARTS
    claims = t0.due_claims()
    assert len(claims) == 1 and len(claims[0].members) == 1  # then announce what is there
    assert claims[0].at == CPI_AT + ANNOUNCE_WINDOW


def test_one_claim_per_publication_and_never_after_the_window() -> None:
    _, radar, clock, t0 = announce_ready(Official(CPI_OK))
    first = t0.due_claims()
    assert len(first) == 1
    assert t0.due_claims() == []  # someone is on it
    assert t0.finish(first[0], "delivered")
    clock.now += timedelta(minutes=5)
    assert t0.due_claims() == []  # announced once, not again
    _, _, late_clock, late = announce_ready(Official(CPI_OK))
    late_clock.now = CPI_AT + ANNOUNCE_WINDOW
    assert late.due_claims() == []  # too late: never started late


def test_a_stop_claims_nothing() -> None:
    _, _, _, t0 = announce_ready(Official(CPI_OK))
    assert t0.due_claims(lambda: False) == []


def test_the_clock_announces_once_by_every_channel(tmp_path: Path) -> None:
    _, radar, clock, t0 = announce_ready(Official(CPI_OK))
    heard: list[str] = []
    sent: list[str] = []

    async def voice(text: str) -> None:
        heard.append(text)

    async def bot(text: str) -> None:
        sent.append(text)

    announcer = services.MacroClock(
        t0, [voice, bot], clock=clock, killswitch=KillSwitch(tmp_path / "kill.json"), text=t0.text()
    )
    assert asyncio.run(announcer.tick()) == 1
    assert len(heard) == len(sent) == 1 and heard[0].startswith("Laut BLS:")
    clock.now += timedelta(minutes=3)
    assert asyncio.run(announcer.tick()) == 0 and len(heard) == 1  # exactly once


def test_a_failing_text_gives_the_claim_back_and_the_clock_goes_on(tmp_path: Path) -> None:
    _, radar, clock, t0 = announce_ready(Official(CPI_OK))
    heard: list[str] = []

    async def voice(text: str) -> None:
        heard.append(text)

    def broken(*_args, **_kwargs):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("kaputt")

    kill = KillSwitch(tmp_path / "kill.json")
    assert (
        asyncio.run(services.MacroClock(t0, [voice], clock=clock, killswitch=kill, text=broken).tick()) == 0
    )
    assert heard == []
    # given back at once: the next clock round (with working words) announces it
    assert (
        asyncio.run(services.MacroClock(t0, [voice], clock=clock, killswitch=kill, text=t0.text()).tick())
        == 1
    )
    assert len(heard) == 1


def test_the_radar_clock_survives_a_broken_round(tmp_path: Path) -> None:
    class Broken:
        calls = 0

        def tick(self, allowed) -> None:  # noqa: ANN001
            Broken.calls += 1
            raise RuntimeError("kaputt")

    clock = services.RadarClock(Broken(), killswitch=KillSwitch(tmp_path / "kill.json"))
    asyncio.run(clock.tick())
    asyncio.run(clock.tick())
    assert Broken.calls == 2


def test_the_radar_round_reads_on_during_a_stop(tmp_path: Path) -> None:
    """Noah 2026-10-16: official values and prices are fetched during a Not-Aus (14.10.: the CPI value was
    lost to a stuck stop) — only a shutdown ends the round."""
    seen: list[bool] = []

    class Round:
        def tick(self, allowed) -> None:  # noqa: ANN001
            seen.append(allowed())

    kill = KillSwitch(tmp_path / "kill.json")
    kill.trigger("Not-Aus")
    clock = services.RadarClock(Round(), killswitch=kill)
    asyncio.run(clock.tick())
    clock.stop()
    asyncio.run(clock.tick())
    assert seen == [True, False]


def test_during_a_stop_an_official_value_is_kept_but_not_said(tmp_path: Path) -> None:
    _, _, clock, t0 = announce_ready(Official(CPI_OK))
    kill = KillSwitch(tmp_path / "kill.json")
    kill.trigger("Not-Aus")
    heard: list[str] = []

    async def voice(text: str) -> None:
        heard.append(text)

    asyncio.run(services.MacroClock(t0, [voice], clock=clock, killswitch=kill, text=t0.text()).tick())
    assert heard == []  # nothing said during the stop
    assert t0.due_claims() != []  # the value is in and waits for its announcement


# --- official values in the calendar ------------------------------------------------------------------


def test_the_calendar_names_the_official_value_with_its_source() -> None:
    _, radar, _, _ = announce_ready(Official(CPI_OK))
    events = [cpi_event("CPI m/m"), cpi_event("Retail Sales m/m")]
    values = radar.official_values([e.id for e in events])
    assert values == {events[0].id: "0,4 % laut BLS"}  # nothing for a release without official value
    text = spoken_calendar(events, "Heute", MacroConfig(), Health(True), with_day=False, actuals=values)
    assert "14:30 US: CPI m/m, Prognose 0,3 %, Vorwert 0,2 %, Ist 0,4 % laut BLS" in text


def test_the_warning_names_the_5_and_60_minute_medians_with_their_sample() -> None:
    """PLAN §14: median reaction after 5/30/60 minutes with n — numbers only, no direction words."""
    from datetime import UTC, datetime

    from ace_core.macro_radar import Scenario
    from ace_core.macro_t0 import horizons_sentence

    def scenario(horizon: int, buckets: dict) -> Scenario:
        return Scenario("e1", "BTC", horizon, datetime(2026, 10, 13, tzinfo=UTC), False, 9, None,
                        {"above": None, "below": None, "inline": None},
                        buckets, 0, 0, {}, 0.5, {})  # fmt: skip

    text = horizons_sentence(
        {5: scenario(5, {"above": (4, 0.002, 0.5)}), 60: scenario(60, {"below": (3, -0.011, 0.6)}), 61: None}
    )
    assert "nach 5 Minuten über Erwartung Median +0,2 % (n=4, 2 von 4 in Richtung des Medians)" in text
    assert "nach 60 Minuten unter Erwartung Median -1,1 % (n=3, 2 von 3 in Richtung des Medians)" in text
    assert "hoch" not in text and "runter" not in text
    assert horizons_sentence({5: scenario(5, {}), 60: None}) == ""
