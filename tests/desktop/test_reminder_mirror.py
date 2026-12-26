"""M5d: the PC's half of „voice reminders on the server“ — it mirrors its pending entries to the core (only
when they changed, never during a Not-Aus), asks the core before it announces a due one, never says one the
core already sent, and reports what it said."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ace_core.server_reminders import TOOL
from ace_desktop.duties_pc import REMIND_WAIT_S, PcDuties
from ace_desktop.reminder_mirror import ReminderMirror
from ace_kernel.calendar import Calendar
from ace_kernel.db import Database
from ace_kernel.killswitch import KillSwitch
from ace_kernel.link import Outbox
from ace_kernel.reminders import ReminderClock

NOW = datetime(2026, 10, 20, 13, 0, tzinfo=UTC)


class FakeLink:
    def __init__(self, db: Database) -> None:
        self.outbox = Outbox(db, sender="desktop-noah")


def _to_core(db: Database) -> list[dict]:
    rows = db.query("SELECT payload FROM outbox WHERE recipient='core' ORDER BY rowid")
    return [json.loads(r["payload"]) for r in rows]


def test_the_pending_list_goes_to_the_core_only_when_it_changed(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    calendar = Calendar(db, clock=lambda: NOW)
    kill = KillSwitch(tmp_path / "STOP")
    mirror = ReminderMirror(calendar, FakeLink(db), killswitch=kill, db=db)
    assert mirror.sync() is True  # once after every start, even empty (the core forgets what was cancelled)
    assert mirror.sync() is False
    gym = calendar.add_reminder("Gym", NOW + timedelta(hours=2))
    calendar.add_event("Party", NOW + timedelta(days=1))  # no reminder: nothing to announce, not mirrored
    assert mirror.sync() is True
    sent = _to_core(db)
    assert [c["tool"] for c in sent] == [TOOL, TOOL]
    assert [(e["id"], e["title"], e["kind"]) for e in sent[-1]["args"]["entries"]] == [
        (gym.id, "Gym", "reminder")
    ]
    calendar.cancel(gym.id)
    kill.trigger("Not-Aus")
    assert mirror.sync() is False  # nothing goes out during a Not-Aus
    kill.clear("noah")
    assert mirror.sync() is True and _to_core(db)[-1]["args"]["entries"] == []


def test_announced_entries_leave_the_list(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    now = [NOW]
    calendar = Calendar(db, clock=lambda: now[0])
    entry = calendar.add_reminder("Ofen", NOW + timedelta(minutes=1))
    assert [e.id for e in calendar.pending()] == [entry.id]
    now[0] = NOW + timedelta(minutes=2)
    calendar.claim_due()
    assert [e.id for e in calendar.pending()] == [entry.id]  # claimed is not said yet
    calendar.confirm(entry.id)
    assert calendar.pending() == []


def _clock(tmp_path: Path, permit, reported: list[str]):  # noqa: ANN001, ANN202
    db = Database(tmp_path / "pc.db")
    now = [NOW]
    calendar = Calendar(db, clock=lambda: now[0])
    entry = calendar.add_reminder("Gym", NOW + timedelta(minutes=1))
    now[0] = NOW + timedelta(minutes=2)
    said: list[str] = []

    async def voice(text: str) -> None:
        said.append(text)

    kill = KillSwitch(tmp_path / "STOP")
    clock = ReminderClock(
        calendar, [voice], clock=lambda: now[0], killswitch=kill, permit=permit,
        on_delivered=lambda due: reported.append(due.entry.id),
    )  # fmt: skip
    return clock, calendar, entry, said, kill


def test_core_already_sent_it_the_pc_says_nothing_and_it_is_done(tmp_path: Path) -> None:
    async def core_has_it(dues) -> dict:  # noqa: ANN001
        return {d.entry.id: False for d in dues}

    reported: list[str] = []
    clock, calendar, _entry, said, _ = _clock(tmp_path, core_has_it, reported)
    assert asyncio.run(clock.tick()) == 0
    assert said == [] and reported == [] and calendar.pending() == []  # never said twice, never again


def test_the_pc_s_own_is_said_and_reported(tmp_path: Path) -> None:
    async def mine(dues) -> dict:  # noqa: ANN001
        return {d.entry.id: True for d in dues}

    reported: list[str] = []
    clock, calendar, entry, said, _ = _clock(tmp_path, mine, reported)
    assert asyncio.run(clock.tick()) == 1
    assert said == ["Erinnerung: Gym."] and reported == [entry.id] and calendar.pending() == []


def test_asking_that_breaks_never_costs_the_reminder(tmp_path: Path) -> None:
    async def broken(dues) -> dict:  # noqa: ANN001
        raise OSError("Datenbank")

    clock, _calendar, _entry, said, _ = _clock(tmp_path, broken, [])
    assert asyncio.run(clock.tick()) == 1 and said == ["Erinnerung: Gym."]


def test_a_not_aus_while_asking_says_nothing(tmp_path: Path) -> None:
    holder: dict = {}

    async def stopped_meanwhile(dues) -> dict:  # noqa: ANN001
        holder["kill"].trigger("Not-Aus")
        return {d.entry.id: True for d in dues}

    clock, calendar, entry, said, kill = _clock(tmp_path, stopped_meanwhile, [])
    holder["kill"] = kill
    assert asyncio.run(clock.tick()) == 0 and said == []
    assert [e.id for e in calendar.pending()] == [entry.id]  # it comes after the stop is lifted


def _answer(db: Database, duties: PcDuties, owner: str) -> None:
    nonce = db.query("SELECT nonce FROM duties_asked")[0]["nonce"]
    duties.from_core(
        "duty.answer", {"kind": "erinnerung", "key": "cal-0123456789ab", "nonce": nonce, "owner": owner}
    )


def test_the_pc_waits_briefly_for_the_core_and_obeys_it(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    duties = PcDuties(db)
    duties.attach(FakeLink(db))

    async def run() -> bool:
        asking = asyncio.create_task(duties.ask("erinnerung", "cal-0123456789ab", wait_s=REMIND_WAIT_S))
        await asyncio.sleep(0.2)
        _answer(db, duties, "core")
        return await asking

    assert asyncio.run(run()) is False
    assert [c["args"]["kind"] for c in _to_core(db)] == ["erinnerung"]


def test_no_answer_the_pc_announces_after_the_short_wait(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    now = [0.0]
    duties = PcDuties(db, monotonic=lambda: now[0])
    duties.attach(FakeLink(db))

    async def run() -> bool:
        asking = asyncio.create_task(duties.ask("erinnerung", "cal-0123456789ab", wait_s=REMIND_WAIT_S))
        await asyncio.sleep(0.1)
        now[0] = REMIND_WAIT_S  # the core is away
        return await asyncio.wait_for(asking, 5)

    assert asyncio.run(run()) is True


def test_a_stop_ends_the_wait(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    duties = PcDuties(db, monotonic=lambda: 0.0)
    duties.attach(FakeLink(db))
    assert asyncio.run(
        asyncio.wait_for(duties.ask("erinnerung", "cal-0123456789ab", wait_s=60, stop=lambda: True), 5)
    )
    assert _to_core(db) == []  # a stop already set: not even the question goes out


def test_a_stop_while_asking_queues_no_further_question(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    duties = PcDuties(db, monotonic=lambda: 0.0)
    duties.attach(FakeLink(db))
    asked: list[str] = []
    permit = duties.permit

    def permit_then_stop(kind, key, *args, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
        asked.append(key)
        return permit(kind, key, *args, **kw)

    duties.permit = permit_then_stop  # type: ignore[method-assign]
    keys = [f"cal-{i:012x}" for i in range(5)]
    result = asyncio.run(
        asyncio.wait_for(duties.ask_many("erinnerung", keys, wait_s=60, stop=lambda: bool(asked)), 5)
    )
    assert asked == keys[:1] and len(_to_core(db)) == 1 and result == dict.fromkeys(keys, True)


def test_cancelled_ids_go_along_and_a_stop_while_building_queues_nothing(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    calendar = Calendar(db, clock=lambda: NOW)
    kill = KillSwitch(tmp_path / "STOP")
    gone = calendar.add_reminder("Zahnarzt", NOW + timedelta(hours=1))
    calendar.cancel(gone.id)

    class StopWhileReading:
        def __getattr__(self, name: str):  # noqa: ANN204
            return getattr(calendar, name)

        def pending(self, limit: int):  # noqa: ANN202
            kill.trigger("Not-Aus")
            return calendar.pending(limit)

    assert ReminderMirror(StopWhileReading(), FakeLink(db), killswitch=kill, db=db).sync() is False  # type: ignore[arg-type]
    assert _to_core(db) == []
    kill.clear("noah")
    assert ReminderMirror(calendar, FakeLink(db), killswitch=kill, db=db).sync() is True
    assert _to_core(db)[-1]["args"]["cancelled"] == [gone.id]


def test_cancelled_while_the_pc_waited_for_the_core_is_not_said(tmp_path: Path) -> None:
    holder: dict = {}

    async def noah_cancels_meanwhile(dues) -> dict:  # noqa: ANN001
        for d in dues:
            holder["calendar"].cancel(d.entry.id)
        return {d.entry.id: True for d in dues}

    clock, calendar, _entry, said, _ = _clock(tmp_path, noah_cancels_meanwhile, [])
    holder["calendar"] = calendar
    assert asyncio.run(clock.tick()) == 0 and said == []


def test_a_backlog_waits_once_for_an_absent_core_not_once_per_entry(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    now = [0.0]
    duties = PcDuties(db, monotonic=lambda: now[0])
    duties.attach(FakeLink(db))
    keys = [f"cal-{i:012x}" for i in range(50)]

    async def run() -> dict:
        asking = asyncio.create_task(duties.ask_many("erinnerung", keys, wait_s=REMIND_WAIT_S))
        for _ in range(1500):
            if len(_to_core(db)) == 50:
                break
            await asyncio.sleep(0.02)
        now[0] = REMIND_WAIT_S  # one wait for all of them
        return await asyncio.wait_for(asking, 30)

    assert asyncio.run(run()) == dict.fromkeys(keys, True)
    assert len(_to_core(db)) == 50  # every question went out at once


def test_every_cancellation_reaches_the_core_once_in_batches(tmp_path: Path) -> None:
    from ace_core.server_reminders import MAX_ENTRIES

    db = Database(tmp_path / "pc.db")
    calendar = Calendar(db, clock=lambda: NOW)
    kill = KillSwitch(tmp_path / "STOP")
    ids = []
    for i in range(MAX_ENTRIES + 20):
        entry = calendar.add_reminder(f"R{i}", NOW + timedelta(minutes=i + 1))
        calendar.cancel(entry.id)
        ids.append(entry.id)
    mirror = ReminderMirror(calendar, FakeLink(db), killswitch=kill, db=db)
    assert mirror.sync() is True and mirror.sync() is True  # the rest in the next round
    assert mirror.sync() is False  # nothing left — however old they are, each went exactly once
    sent = [i for c in _to_core(db) for i in c["args"]["cancelled"]]
    assert sorted(sent) == sorted(ids)
    restarted = ReminderMirror(calendar, FakeLink(db), killswitch=kill, db=db)
    assert (
        restarted.sync() is True and _to_core(db)[-1]["args"]["cancelled"] == []
    )  # not again after a restart


def test_the_report_waits_out_a_not_aus(tmp_path: Path) -> None:
    holder: dict = {}

    async def mine(dues) -> dict:  # noqa: ANN001
        return {d.entry.id: True for d in dues}

    reported: list[str] = []
    clock, _calendar, _entry, said, kill = _clock(tmp_path, mine, reported)
    holder["kill"] = kill

    async def voice_then_stop(text: str) -> None:
        said.append(text)
        kill.trigger("Not-Aus")  # the stop comes while Ace speaks

    clock._channels = [voice_then_stop]  # type: ignore[attr-defined]
    asyncio.run(clock.tick())
    assert said == ["Erinnerung: Gym."] and reported == []  # said, but no message to the core during the stop


def test_each_list_has_a_higher_revision_also_after_a_restart(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    calendar = Calendar(db, clock=lambda: NOW)
    kill = KillSwitch(tmp_path / "STOP")
    ReminderMirror(calendar, FakeLink(db), killswitch=kill, db=db).sync()
    calendar.add_reminder("Gym", NOW + timedelta(hours=1))
    ReminderMirror(calendar, FakeLink(db), killswitch=kill, db=db).sync()
    sent = [c["args"] for c in _to_core(db)]
    assert [a["rev"] for a in sent] == [1, 2] and sent[0]["series"] == sent[1]["series"]


def test_too_many_from_an_old_calendar_is_said_in_the_log(tmp_path: Path) -> None:
    from ace_core.server_reminders import MAX_ENTRIES
    from loguru import logger

    db = Database(tmp_path / "pc.db")
    calendar = Calendar(db, clock=lambda: NOW)
    for i in range(MAX_ENTRIES):
        calendar.add_reminder(f"R{i}", NOW + timedelta(minutes=i + 1))
    with db.transaction() as conn:  # an entry from before the limit existed
        conn.execute(
            "INSERT INTO calendar (id, kind, title, starts_at, remind_at, created_by, created_at)"
            " VALUES ('cal-ffffffffffff', 'reminder', 'Alt', '2026-10-25T10:00:00.000Z',"
            " '2026-10-25T10:00:00.000Z', 'noah', '2026-10-01T10:00:00.000Z')"
        )
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="WARNING")
    try:
        ReminderMirror(calendar, FakeLink(db), killswitch=KillSwitch(tmp_path / "STOP"), db=db).sync()
    finally:
        logger.remove(sink)
    assert len(_to_core(db)[-1]["args"]["entries"]) == MAX_ENTRIES
    assert any(f"{MAX_ENTRIES + 1} offen" in line for line in lines)


def test_a_stop_while_the_revision_is_counted_queues_nothing(tmp_path: Path) -> None:
    db = Database(tmp_path / "pc.db")
    calendar = Calendar(db, clock=lambda: NOW)
    kill = KillSwitch(tmp_path / "STOP")
    mirror = ReminderMirror(calendar, FakeLink(db), killswitch=kill, db=db)
    count = mirror._next_rev

    def count_then_stop() -> int | None:
        rev = count()
        kill.trigger("Not-Aus")
        return rev

    mirror._next_rev = count_then_stop  # type: ignore[method-assign]
    assert mirror.sync() is False and _to_core(db) == []
