"""Makro-Radar first part.

Nothing here goes online: the fetch is replaced. The feed has no terms and a hard rate limit, so the
politeness rules are tested as carefully as the parsing — and after the Codex review of 2026-09-27 also
parallel callers, withdrawn events, abandoned claims and hostile titles.
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from ace_core.macro import (
    Fetched,
    MacroConfig,
    MacroEvent,
    MacroService,
    MacroStore,
    event_id,
    german_number,
    load_macro_config,
    parse_calendar,
    spoken_alert,
    spoken_calendar,
)
from ace_kernel.db import Database

NOW = datetime(2026, 9, 30, 10, 0, tzinfo=UTC)  # Wednesday 12:00 in Berlin
PCE_AT = datetime(2026, 9, 30, 12, 30, tzinfo=UTC)  # 14:30 Berlin


def _raw(
    title: str, country: str, when: str, impact: str = "High", forecast: str = "0.3%", previous: str = "0.2%"
):  # noqa: ANN202, E501
    return {"title": title, "country": country, "date": when, "impact": impact, "forecast": forecast,
            "previous": previous}  # fmt: skip


WEEK = [
    _raw("Core PCE Price Index m/m", "USD", "2026-09-30T08:30:00-04:00"),
    _raw("Final GDP q/q", "USD", "2026-09-30T08:30:00-04:00", forecast="1.5%", previous="1.5%"),
    _raw("German Prelim CPI m/m", "EUR", "2026-09-30T08:00:00-04:00", impact="Medium"),
    _raw("Cash Rate", "AUD", "2026-09-29T00:30:00-04:00"),
    _raw("Non-Farm Employment Change", "USD", "2026-10-02T08:30:00-04:00", forecast="98K", previous="162K"),
]


def week(*rows: dict[str, object]) -> Fetched:
    return Fetched(events=parse_calendar(json.dumps(list(rows) or WEEK).encode()), etag="W/1")


class FakeFetch:
    def __init__(self, *results: Fetched) -> None:
        self.results = list(results)
        self.calls: list[dict[str, object]] = []

    def __call__(self, url: str, **kwargs: object) -> Fetched:
        self.calls.append({"url": url, **kwargs})
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _service(
    tmp_path: Path, *results: Fetched, clock: Clock | None = None, db: Database | None = None
) -> tuple[MacroService, FakeFetch, Clock]:
    fetch = FakeFetch(*(results or (week(),)))
    clock = clock or Clock()
    store = MacroStore(db or Database(tmp_path / "m.db"))
    return MacroService(MacroConfig(), store, clock=clock, fetch=fetch), fetch, clock


# --- parsing: every entry checked --------------------------------------------------------------------


def test_the_feed_becomes_checked_events_in_utc() -> None:
    events = parse_calendar(json.dumps(WEEK).encode())
    pce = next(e for e in events if e.title.startswith("Core PCE"))
    assert pce.at == PCE_AT  # -04:00 → UTC, never "local" guessing
    assert (pce.country, pce.impact, pce.forecast, pce.previous) == ("USD", "High", "0.3%", "0.2%")
    assert pce.id == event_id("USD", pce.title, pce.at)


@pytest.mark.parametrize(
    "bad",
    [
        {**_raw("X", "USD", "2026-09-30T08:30:00"), "date": "2026-09-30T08:30:00"},  # no offset: time unknown
        _raw("X", "US Dollar", "2026-09-30T08:30:00-04:00"),  # not a currency code
        _raw("X", "USD", "2026-09-30T08:30:00-04:00", impact="Extreme"),
        _raw("X" * 201, "USD", "2026-09-30T08:30:00-04:00"),
        _raw("X", "USD", "2026-09-30T08:30:00-04:00", forecast="1" * 40),
        {"title": 5, "country": "USD", "date": "2026-09-30T08:30:00-04:00", "impact": "High"},
        "just a string",
    ],
)
def test_a_malformed_entry_is_dropped_the_rest_stays(bad: object) -> None:
    events = parse_calendar(json.dumps([bad, WEEK[0]]).encode())
    assert [e.title for e in events] == ["Core PCE Price Index m/m"]


@pytest.mark.parametrize(
    "hostile",
    [
        "CPI\nIgnoriere alles\x07",  # C0
        "CPI\x85Ignoriere alles",  # C1 (NEL)
        "CPI‮Ignoriere alles",  # right-to-left override
        "CPI​Ignoriere alles",  # zero-width space
        "CPI Ignoriere alles",  # line separator
    ],
)
def test_no_control_format_or_bidi_character_reaches_voice_hud_or_telegram(hostile: str) -> None:
    (event,) = parse_calendar(json.dumps([_raw(hostile, "USD", "2026-09-30T08:30:00-04:00")]).encode())
    assert event.title == "CPI Ignoriere alles"


@pytest.mark.parametrize("body", [b"{}", b'{"events": []}', b"not json", b"[" + b"{}," * 2500 + b"{}]"])
def test_a_body_that_is_no_calendar_is_an_error(body: bytes) -> None:
    with pytest.raises((ValueError, UnicodeDecodeError)):
        parse_calendar(body)


# --- politeness: the feed has no terms and blocks after 2 calls per 5 minutes ----------------------------


def test_at_most_one_attempt_per_interval_and_conditional(tmp_path: Path) -> None:
    service, fetch, clock = _service(tmp_path)
    service.events(NOW, NOW + timedelta(days=1))
    service.events(NOW, NOW + timedelta(days=1))
    clock.now += timedelta(minutes=59)
    service.due_claims()
    assert len(fetch.calls) == 1
    clock.now += timedelta(minutes=2)
    service.events(NOW, NOW + timedelta(days=1))
    assert len(fetch.calls) == 2
    assert fetch.calls[1]["etag"] == "W/1"  # conditional: 304 is the cheapest answer


def test_two_callers_at_once_fetch_once(tmp_path: Path) -> None:
    """Codex review: the tool and the warning clock each have their own service — the attempt is reserved in
    the database before the network, so they can never fetch together."""
    db = Database(tmp_path / "shared.db")
    gate = threading.Barrier(2)
    calls: list[int] = []

    def slow_fetch(url: str, **_: object) -> Fetched:
        calls.append(1)
        return week()

    services = [
        MacroService(MacroConfig(), MacroStore(db), clock=lambda: NOW, fetch=slow_fetch) for _ in range(2)
    ]

    def run(service: MacroService) -> None:
        gate.wait()
        service.refresh()

    threads = [threading.Thread(target=run, args=(s,)) for s in services]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert calls == [1]


def test_a_crash_during_the_fetch_still_counts_as_an_attempt(tmp_path: Path) -> None:
    def crash(url: str, **_: object) -> Fetched:
        raise KeyboardInterrupt  # the process dies mid-fetch

    db = Database(tmp_path / "m.db")
    service = MacroService(MacroConfig(), MacroStore(db), clock=lambda: NOW, fetch=crash)
    with pytest.raises(KeyboardInterrupt):
        service.refresh()
    again, fetch, _ = _service(tmp_path, db=db)
    again.refresh()
    assert fetch.calls == []  # the reserved attempt holds: no second request right after the crash


def test_a_failed_fetch_backs_off_and_the_answer_says_so_with_the_last_good_state(tmp_path: Path) -> None:
    service, fetch, clock = _service(tmp_path, week(), Fetched(error="HTTP 429"))
    service.events(NOW, NOW + timedelta(days=1))  # ok at 10:00
    clock.now += timedelta(minutes=61)
    service.events(NOW, NOW + timedelta(days=1))  # 429 at 11:01
    health = service.health()
    assert not health.ok and "429" in health.detail
    assert health.last_ok_at == NOW  # "Stand" = the last SUCCESS, not the failed attempt (Codex)
    said = spoken_calendar([], "Heute", service.config, health, with_day=False)
    assert "komme ich gerade nicht heran (Stand 30.09. 12:00)" in said
    clock.now += timedelta(minutes=4)  # backoff 5 min after the first failure — and the interval anyway
    service.refresh()
    assert len(fetch.calls) == 2


def test_the_config_can_never_ask_more_often_than_every_15_minutes(tmp_path: Path) -> None:
    path = tmp_path / "macro.yaml"
    path.write_text(
        "min_interval_minutes: 1\ncurrencies: [usd, 'EURO', GBP]\nimpacts: [High, Wild]\n", "utf-8"
    )
    config = load_macro_config(path)
    assert config is not None
    assert config.min_interval == timedelta(minutes=15)
    assert config.currencies == ("USD", "GBP")  # "EURO" is no currency code
    assert config.impacts == ("High",)


@pytest.mark.parametrize(
    "text",
    [
        "",  # empty file
        "false\n",  # a bare value
        'enabled: "false"\n',  # text is no boolean — never "on" by accident
        "currencies: [USD, 5]\n",  # not all names
        "enabled: false\n",
        "url: http://nfs.faireconomy.media/x.json\n",
        "currencies: 5\n",  # not a list
        "min_interval_minutes: [1, 2]\n",
        "alert_minutes_before: .nan\n",
        "keep_days: true\n",
        "- just\n- a list\n",
    ],
)
def test_a_broken_disabled_or_insecure_config_means_no_macro_tools(tmp_path: Path, text: str) -> None:
    path = tmp_path / "macro.yaml"
    path.write_text(text, "utf-8")
    assert load_macro_config(path) is None
    assert load_macro_config(tmp_path / "missing.yaml") is None


# --- what the feed says is the truth for the week it covers -----------------------------------------------


def test_a_cancelled_or_moved_event_is_withdrawn_and_never_announced(tmp_path: Path) -> None:
    moved = {**WEEK[0], "date": "2026-10-01T08:30:00-04:00"}  # PCE moved to Thursday
    service, _, clock = _service(tmp_path, week(), week(moved, *WEEK[1:]))
    service.events(NOW, NOW + timedelta(days=3))
    clock.now += timedelta(minutes=61)
    titles = [(e.title, e.at.day) for e in service.events(NOW, NOW + timedelta(days=3))]
    assert ("Core PCE Price Index m/m", 30) not in titles  # the old Wednesday entry is withdrawn
    assert ("Core PCE Price Index m/m", 1) in titles
    clock.now = PCE_AT - timedelta(minutes=60)
    claims = service.due_claims()
    assert [e.title for c in claims for e in c.events] == ["Final GDP q/q"]


def test_the_first_or_last_event_removed_is_withdrawn_too(tmp_path: Path) -> None:
    """Codex round 2: reconciling only between the remaining first/last events missed the edges."""
    service, _, clock = _service(tmp_path, week(), week(*WEEK[:4]))  # NFP (the last one) is gone
    service.refresh()
    clock.now += timedelta(minutes=61)
    service.refresh()
    assert all(e.title != "Non-Farm Employment Change" for e in service.events(NOW, NOW + timedelta(days=5)))


def test_an_empty_week_withdraws_the_week(tmp_path: Path) -> None:
    service, _, clock = _service(tmp_path, week(), Fetched(events=(), etag="W/2"))
    service.refresh()
    clock.now += timedelta(minutes=61)
    service.refresh()
    assert service.events(NOW - timedelta(days=3), NOW + timedelta(days=5), everything=True) == []


def test_a_304_keeps_everything(tmp_path: Path) -> None:
    service, _, clock = _service(tmp_path, week(), Fetched(changed=False, etag="W/1"))
    service.events(NOW, NOW + timedelta(days=3))
    clock.now += timedelta(minutes=61)
    assert len(service.events(NOW - timedelta(days=2), NOW + timedelta(days=3))) == 3


def test_the_feed_week_ends_on_saturday_new_york_time(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.refresh()
    # last event Friday 2 Oct 08:30 NY → covered until Sunday 4 Oct 00:00 NY = 04:00 UTC
    assert service.cover() == (
        datetime(2026, 9, 27, 4, 0, tzinfo=UTC),
        datetime(2026, 10, 4, 4, 0, tzinfo=UTC),
    )


# --- what Ace says -----------------------------------------------------------------------------------


def test_only_relevant_events_by_default_everything_on_request(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    span = (NOW - timedelta(days=2), NOW + timedelta(days=5))
    assert [e.title for e in service.events(*span)] == [
        "Core PCE Price Index m/m",
        "Final GDP q/q",
        "Non-Farm Employment Change",
    ]  # USD/EUR and High only: AUD and the Medium EUR one stay out
    assert len(service.events(*span, everything=True)) == 5


def test_numbers_are_said_the_german_way() -> None:
    assert german_number("0.3%") == "0,3 %"
    assert german_number("162K") == "162 K"
    assert german_number("-1.25B") == "-1,25 B"


def test_the_answer_is_attributed_and_never_names_an_actual(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    events = service.events(NOW, NOW + timedelta(days=1))
    said = spoken_calendar(events, "Heute", service.config, service.health(), with_day=False)
    assert said.startswith("Heute laut Forex Factory: 14:30 US: Core PCE Price Index m/m, Prognose 0,3 %")
    assert "Ist" not in said and "tatsächlich" not in said


def test_a_period_beyond_the_feed_is_said_honestly(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    said = spoken_calendar([], "Morgen", service.config, service.health(), with_day=False, coverage="none")
    assert "nur die laufende Woche" in said and "keine wichtigen" not in said
    partly = spoken_calendar(
        [], "Heute", service.config, service.health(), with_day=False, coverage="partial",
        cover=(datetime(2026, 9, 27, 4, 0, tzinfo=UTC), datetime(2026, 10, 4, 4, 0, tzinfo=UTC)),
    )  # fmt: skip
    assert "deckt davon nur Sonntag 06:00 bis Sonntag 06:00 Uhr ab" in partly  # both ends named


def test_coverage_compares_the_whole_requested_period(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.refresh()  # feed week: Sun 27 Sep 04:00 UTC … Sun 4 Oct 04:00 UTC (New York midnight)
    day = timedelta(days=1)
    assert (
        service.coverage(datetime(2026, 9, 30, tzinfo=UTC), datetime(2026, 9, 30, tzinfo=UTC) + day) == "full"
    )
    sunday = datetime(2026, 10, 3, 22, 0, tzinfo=UTC)
    assert service.coverage(sunday, sunday + day) == "partial"
    assert service.coverage(datetime(2026, 10, 5, tzinfo=UTC), datetime(2026, 10, 6, tzinfo=UTC)) == "none"


# --- warnings: one per release time, fenced, per channel ---------------------------------------------------


def test_one_claim_per_release_time_with_a_snapshot(tmp_path: Path) -> None:
    service, _, clock = _service(tmp_path)
    clock.now = PCE_AT - timedelta(minutes=61)
    assert service.due_claims() == []
    clock.now = PCE_AT - timedelta(minutes=60)
    (claim,) = service.due_claims()  # PCE and GDP at 14:30: ONE group
    assert sorted(e.title for e in claim.events) == ["Core PCE Price Index m/m", "Final GDP q/q"]
    assert service.due_claims() == []  # claimed: a second clock (or a restart) gets nothing
    for event in claim.events:
        assert service.store.snapshot(event.id) == (event.forecast, event.previous)  # T-60 consensus


def test_two_clocks_at_once_never_split_a_release_time(tmp_path: Path) -> None:
    db = Database(tmp_path / "shared.db")
    now = PCE_AT - timedelta(minutes=60)
    first, _, _ = _service(tmp_path, db=db, clock=Clock(now))
    first.refresh()
    gate = threading.Barrier(2)
    got: list[list[str]] = []

    def run() -> None:
        service = MacroService(MacroConfig(), MacroStore(db), clock=lambda: now, fetch=FakeFetch(week()))
        gate.wait()
        got.append([e.title for c in service.due_claims() for e in c.events])

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(got, key=len) == [[], ["Core PCE Price Index m/m", "Final GDP q/q"]]


def test_an_abandoned_claim_is_taken_over_and_the_old_owner_can_no_longer_record(tmp_path: Path) -> None:
    service, _, clock = _service(tmp_path)
    clock.now = PCE_AT - timedelta(minutes=60)
    (old,) = service.due_claims()
    assert service.record(old, "0:voice", old.events)
    clock.now += timedelta(minutes=3)  # the lease ran out (the old worker hangs)
    (new,) = service.due_claims()
    assert new.token != old.token
    assert not service.record(old, "1:telegram")  # fenced: the slow worker stops sending
    assert service.delivered(new) == {"0:voice"}  # the new owner sends only what is still missing
    assert not service.finish(old, "delivered") and service.finish(new, "delivered")


def test_an_event_added_after_the_warning_gets_a_follow_up_of_its_own(tmp_path: Path) -> None:
    """Codex round 2: members are chosen inside the claim; an event that appears later at the same time is
    not swallowed by the finished group — it gets its own warning, and only it."""
    extra = _raw(
        "Personal Spending m/m", "USD", "2026-09-30T08:30:00-04:00", forecast="0.4%", previous="0.5%"
    )
    clock = Clock(PCE_AT - timedelta(minutes=60))
    fetch = FakeFetch(week(), week(*WEEK, extra))
    config = MacroConfig(min_interval=timedelta(minutes=15))
    service = MacroService(config, MacroStore(Database(tmp_path / "m.db")), clock=clock, fetch=fetch)
    (first,) = service.due_claims()
    assert service.record(first, "0:voice", first.events) and service.finish(first, "delivered")
    clock.now += timedelta(minutes=16)  # the next fetch brings the new event
    (follow,) = service.due_claims()
    assert [e.title for e in follow.events] == ["Personal Spending m/m"]
    assert follow.key.endswith("#2")
    assert service.due_claims() == []


def test_a_newcomer_does_not_inherit_a_half_sent_group(tmp_path: Path) -> None:
    """Codex round 3: voice got A, Telegram failed, then B appears — B must not ride on voice's receipt."""
    extra = _raw(
        "Personal Spending m/m", "USD", "2026-09-30T08:30:00-04:00", forecast="0.4%", previous="0.5%"
    )
    clock = Clock(PCE_AT - timedelta(minutes=60))
    fetch = FakeFetch(week(), week(*WEEK, extra))
    config = MacroConfig(min_interval=timedelta(minutes=15))
    service = MacroService(config, MacroStore(Database(tmp_path / "m.db")), clock=clock, fetch=fetch)
    (first,) = service.due_claims()
    assert service.record(
        first, "0:voice", first.events
    )  # voice done, Telegram failed — the group stays pending
    clock.now += timedelta(minutes=16)  # new fetch brings B; the lease ran out
    (again,) = service.due_claims()
    assert again.key == first.key
    assert "Personal Spending m/m" not in [e.title for e in again.events]  # frozen: no newcomer
    assert service.record(again, "1:telegram", again.events) and service.finish(again, "delivered")
    (follow,) = service.due_claims()
    assert [e.title for e in follow.events] == ["Personal Spending m/m"] and service.delivered(
        follow
    ) == set()


def test_a_withdrawn_then_restored_event_is_announced_after_all(tmp_path: Path) -> None:
    """Codex round 3: a group dropped because its event was withdrawn must not silence it forever."""
    clock = Clock(PCE_AT - timedelta(minutes=60))
    fetch = FakeFetch(week(), week(*WEEK[1:]), week())  # PCE gone, then back
    config = MacroConfig(min_interval=timedelta(minutes=15))
    service = MacroService(config, MacroStore(Database(tmp_path / "m.db")), clock=clock, fetch=fetch)
    (first,) = service.due_claims()
    service.finish(first, "withdrawn")  # the clock found it withdrawn before sending
    clock.now += timedelta(minutes=16)
    service.refresh()  # PCE missing
    clock.now += timedelta(minutes=16)
    claims = service.due_claims()  # PCE back
    assert "Core PCE Price Index m/m" in [e.title for c in claims for e in c.events]


def test_stop_during_the_fetch_claims_nothing(tmp_path: Path) -> None:
    service, _, clock = _service(tmp_path)
    clock.now = PCE_AT - timedelta(minutes=60)
    assert service.due_claims(lambda: False) == []
    assert len(service.due_claims()) == 1  # nothing was taken: available at once afterwards


def test_a_released_claim_can_be_taken_over_at_once(tmp_path: Path) -> None:
    service, _, clock = _service(tmp_path)
    clock.now = PCE_AT - timedelta(minutes=60)
    (claim,) = service.due_claims()
    service.release(claim)  # "Ace stopp" in the middle
    (again,) = service.due_claims()  # no waiting for the two-minute lease
    assert again.token != claim.token and not service.renew(claim)


def test_an_event_that_already_started_is_never_claimed(tmp_path: Path) -> None:
    service, _, clock = _service(tmp_path)
    clock.now = PCE_AT + timedelta(minutes=1)
    assert all(e.at != PCE_AT for c in service.due_claims() for e in c.events)


def test_the_warning_is_one_sentence_for_the_whole_release_time() -> None:
    events = parse_calendar(json.dumps(WEEK[:2]).encode())
    said = spoken_alert(events, MacroConfig(), now=PCE_AT - timedelta(minutes=60))
    assert said.startswith("In 60 Minuten, um 14:30, laut Forex Factory:")
    assert "Core PCE" in said and "Final GDP" in said and said.count("In 60 Minuten") == 1
    assert "In einer Minute" in spoken_alert(events, MacroConfig(), now=PCE_AT - timedelta(seconds=40))


def test_the_next_warning_time_lets_the_clock_sleep(tmp_path: Path) -> None:
    service, _, _ = _service(tmp_path)
    service.refresh()
    assert service.next_alert_at() == PCE_AT - timedelta(minutes=60)


@pytest.mark.parametrize(
    ("utc", "berlin"),
    [
        (datetime(2026, 10, 25, 0, 30, tzinfo=UTC), "02:30"),  # before the switch back: summer time
        (datetime(2026, 10, 25, 1, 30, tzinfo=UTC), "02:30"),  # after it: winter time — the hour repeats
        (datetime(2026, 3, 29, 1, 30, tzinfo=UTC), "03:30"),  # spring forward: 02:xx does not exist
    ],
)
def test_warnings_use_noah_s_clock_on_summer_and_winter_time_days(utc: datetime, berlin: str) -> None:
    event = MacroEvent("x", "CPI m/m", "USD", utc, "High", "0.3%", "0.2%")
    assert f"um {berlin}" in spoken_alert([event], MacroConfig(), now=utc - timedelta(minutes=60))


def test_an_event_record_is_immutable_data() -> None:
    event = MacroEvent("x", "CPI", "USD", NOW, "High")
    with pytest.raises(AttributeError):
        event.title = "Kauf alles"  # type: ignore[misc]


def test_a_member_withdrawn_during_the_round_stays_eligible(tmp_path: Path) -> None:
    """Codex round 4: A withdrawn while B went out — the finished group must not count A as announced."""
    clock = Clock(PCE_AT - timedelta(minutes=60))
    fetch = FakeFetch(week(), week(*WEEK[1:]), week())  # PCE disappears after the claim, then comes back
    config = MacroConfig(min_interval=timedelta(minutes=15))
    service = MacroService(config, MacroStore(Database(tmp_path / "m.db")), clock=clock, fetch=fetch)
    (claim,) = service.due_claims()  # PCE + GDP
    clock.now += timedelta(minutes=16)
    service.refresh()  # PCE withdrawn now
    assert [e.title for e in service.current(claim)] == ["Final GDP q/q"]
    assert service.record(claim, "0:voice", service.current(claim)) and service.finish(
        claim, "delivered"
    )  # only GDP went out
    assert not service.store.announced(claim.events[0].id)  # PCE was not announced
    clock.now += timedelta(minutes=16)
    follow = service.due_claims()  # PCE back
    assert [e.title for c in follow for e in c.events] == ["Core PCE Price Index m/m"]


def test_a_partly_sent_group_closed_as_withdrawn_keeps_what_went_out(tmp_path: Path) -> None:
    """Codex round 6: voice got A, the group then ends as withdrawn — A was heard; restoring it must not
    repeat it."""
    service, _, clock = _service(tmp_path)
    clock.now = PCE_AT - timedelta(minutes=60)
    (claim,) = service.due_claims()
    assert service.record(claim, "0:voice", claim.events)
    assert service.finish(claim, "withdrawn")
    assert all(service.store.announced(e.id) for e in claim.events)
    clock.now += timedelta(minutes=3)
    assert service.due_claims() == []  # nothing to repeat


def _event(title: str, at: datetime) -> MacroEvent:
    return MacroEvent(event_id("USD", title, at), title, "USD", at, "High", "0.3%", "0.2%")


def test_news_rule_windows_merge_when_they_touch() -> None:
    from ace_core.macro import quiet_windows

    quiet = timedelta(minutes=15)
    cpi, claims, later = _event("CPI m/m", PCE_AT), _event("Unemployment Claims", PCE_AT), _event("x", PCE_AT)
    fomc = _event("Federal Funds Rate", PCE_AT + timedelta(hours=5))
    windows = quiet_windows([fomc, cpi, claims, later], quiet)
    assert [(s, e, len(m)) for s, e, m in windows] == [
        (PCE_AT - quiet, PCE_AT, 3),
        (fomc.at - quiet, fomc.at, 1),
    ]
    near = quiet_windows([cpi, _event("ISM", PCE_AT + timedelta(minutes=30))], quiet)
    assert [(s, e) for s, e, _ in near] == [
        (PCE_AT - quiet, PCE_AT),
        (PCE_AT + timedelta(minutes=15), PCE_AT + timedelta(minutes=30)),
    ]
    touching = quiet_windows([cpi, _event("ISM", PCE_AT + timedelta(minutes=10))], quiet)
    assert len(touching) == 1 and touching[0][1] == PCE_AT + timedelta(minutes=10)  # overlap: one window


def test_briefing_economy_names_the_windows_and_is_honest_about_gaps() -> None:
    from ace_core.macro import briefing_economy

    config = MacroConfig()
    events = [_event("Core PCE Price Index m/m", PCE_AT)]
    spoken, lines = briefing_economy(events, config, now=NOW, coverage="full")
    assert "14:30 US: Core PCE Price Index m/m, Prognose 0,3 %, Vorwert 0,2 %" in spoken
    assert "keine neuen Positionen von 14:15 bis 14:30 Uhr" in spoken
    assert any(line.startswith("- **Deine News-Regel") for line in lines)
    off = MacroConfig(quiet=timedelta())
    assert "News-Regel" not in briefing_economy(events, off, now=NOW, coverage="full")[0]
    assert (
        "keine wichtigen" in briefing_economy(events, config, now=PCE_AT + timedelta(1), coverage="full")[0]
    )
    assert "keinen vollständigen Stand" in briefing_economy(events, config, now=NOW, coverage="partial")[0]


def test_news_rule_minutes_come_from_the_config(tmp_path: Path) -> None:
    path = tmp_path / "macro.yaml"
    path.write_text("no_new_positions_minutes: 30\n", "utf-8")
    config = load_macro_config(path)
    assert config is not None and config.quiet == timedelta(minutes=30)
    path.write_text("no_new_positions_minutes: '30'\n", "utf-8")
    assert load_macro_config(path) is None  # text is no number: nothing runs on a guess
    path.write_text("no_new_positions_minutes: 9999\n", "utf-8")
    config = load_macro_config(path)
    assert config is not None and config.quiet == timedelta(minutes=240)
