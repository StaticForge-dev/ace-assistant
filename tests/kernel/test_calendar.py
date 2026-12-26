"""M6a calendar: reminders fire exactly once, late ones are not dropped, cancelled ones never fire."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database

from .conftest import FakeClock

BERLIN = ZoneInfo("Europe/Berlin")


def _cal(clock: FakeClock, db: Database | None = None) -> Calendar:
    return Calendar(db or Database(), clock=clock)


def test_a_reminder_fires_on_time_and_only_once(clock: FakeClock) -> None:
    cal = _cal(clock)
    entry = cal.add_reminder("Trading Review", clock.now + timedelta(minutes=10))
    assert cal.claim_due() == []
    clock.advance(minutes=10)
    (due,) = cal.claim_due()
    assert due.entry.id == entry.id and not due.late
    assert cal.claim_due() == []  # never twice


def test_two_schedulers_on_one_database_announce_it_once(clock: FakeClock) -> None:
    db = Database()
    pc, core = _cal(clock, db), _cal(clock, db)
    pc.add_reminder("Wasser trinken", clock.now)
    assert len(pc.claim_due()) + len(core.claim_due()) == 1


def test_an_overdue_reminder_still_fires_marked_late(clock: FakeClock) -> None:
    cal = _cal(clock)
    cal.add_reminder("Call mit Kunde", clock.now + timedelta(minutes=5))
    clock.advance(hours=3)  # PC was off
    (due,) = cal.claim_due()
    assert due.late


def test_cancelled_entries_never_fire(clock: FakeClock) -> None:
    cal = _cal(clock)
    entry = cal.add_timer(5)
    assert cal.cancel(entry.id)
    clock.advance(minutes=6)
    assert cal.claim_due() == []
    assert not cal.cancel(entry.id)


def test_events_with_a_lead_time_remind_before_they_start(clock: FakeClock) -> None:
    cal = _cal(clock)
    start = clock.now + timedelta(hours=2)
    cal.add_event("Zahnarzt", start, remind_before=timedelta(minutes=30))
    clock.advance(hours=1, minutes=30)
    (due,) = cal.claim_due()
    assert due.entry.title == "Zahnarzt" and due.entry.starts_at == start


def test_berlin_times_survive_the_switch_to_winter_time(clock: FakeClock) -> None:
    cal = _cal(clock)
    summer = datetime(2026, 9, 22, 10, 0, tzinfo=BERLIN)
    winter = datetime(2026, 10, 26, 10, 0, tzinfo=BERLIN)  # after the clocks went back
    cal.add_reminder("Sommer", summer)
    cal.add_reminder("Winter", winter)
    entries = cal.between(datetime(2026, 9, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC))
    assert [e.starts_at.astimezone(BERLIN).hour for e in entries] == [10, 10]
    assert [e.starts_at.astimezone(UTC).hour for e in entries] == [8, 9]


def test_between_lists_the_day_without_timers(clock: FakeClock) -> None:
    cal = _cal(clock)
    cal.add_event("Gym", clock.now + timedelta(hours=1))
    cal.add_timer(10)
    day = cal.between(clock.now, clock.now + timedelta(days=1))
    assert [e.title for e in day] == ["Gym"]
    assert cal.next_due_at() == clock.now + timedelta(minutes=10)


def test_naive_times_and_bad_input_are_refused(clock: FakeClock) -> None:
    cal = _cal(clock)
    with pytest.raises(ValueError, match="Zeitzone"):
        cal.add_reminder("x", datetime(2026, 9, 22, 10, 0))
    with pytest.raises(ValueError):
        cal.add_reminder("   ", clock.now)
    with pytest.raises(ValueError):
        cal.add_timer(0)


def test_an_unconfirmed_reminder_comes_back_after_the_lease(clock: FakeClock) -> None:
    """Crash or every channel down between claiming and announcing: the reminder must not be lost."""
    from ace_kernel.calendar import CLAIM_LEASE

    cal = _cal(clock)
    entry = cal.add_reminder("Trading Review", clock.now)
    (first,) = cal.claim_due()
    assert cal.claim_due() == []  # nobody else takes it while it is being announced
    assert cal.next_due_at() == clock.now + CLAIM_LEASE
    clock.advance(minutes=3)
    (again,) = cal.claim_due()
    assert again.entry.id == first.entry.id == entry.id
    cal.confirm(entry.id)
    clock.advance(hours=1)
    assert cal.claim_due() == [] and cal.next_due_at() is None  # confirmed = done for good


def test_a_confirmed_reminder_can_no_longer_be_cancelled_but_a_claimed_one_can(clock: FakeClock) -> None:
    cal = _cal(clock)
    claimed = cal.add_reminder("A", clock.now)
    done = cal.add_reminder("B", clock.now)
    cal.claim_due()
    cal.confirm(done.id)
    assert cal.cancel(claimed.id) is True
    assert cal.cancel(done.id) is False


def test_an_old_database_does_not_repeat_what_already_fired(tmp_path, clock: FakeClock) -> None:  # noqa: ANN001
    """Databases from before 2026-09-24 have no announced_at: what fired there counts as announced."""
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE calendar (id TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL,"
        " starts_at TEXT NOT NULL, remind_at TEXT, created_by TEXT NOT NULL, created_at TEXT NOT NULL,"
        " fired_at TEXT, cancelled_at TEXT)"
    )
    stamp = "2026-09-20T08:00:00Z"
    old.execute(
        "INSERT INTO calendar VALUES ('cal-old','reminder','Alt',?,?,'noah',?,?,NULL)",
        (stamp, stamp, stamp, stamp),
    )
    old.commit()
    old.close()
    cal = _cal(clock, Database(path))
    clock.advance(hours=24)
    assert cal.claim_due() == []
